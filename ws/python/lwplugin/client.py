"""WS 客户端：订阅分发、按账号调用、重连恢复及持久化事件确认。"""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import traceback
from contextlib import asynccontextmanager
from collections import OrderedDict
from contextvars import ContextVar
from ipaddress import ip_address
from typing import Any, Awaitable, Callable, Dict, Iterable, List, Optional, Sequence, Set, Union

import websockets
from websockets.exceptions import ConnectionClosed, ConnectionClosedOK

from .endpoint import Endpoint, load_endpoint
from .wechat import Wechat, source_event, new_key
from .telegram import Telegram
from .calls import Calls
from .events import ALL_EVENTS, MESSAGE_RECEIVED, GROUP_REFRESH_HINT, SYNC_HINT, MESSAGE_FILTER, Event, HostInfo, text_segment

LOGGER = logging.getLogger("lwplugin")

PROTOCOL_VERSION = 2
_MAX_PENDING_EVENTS = 512

Handler = Callable[["Event", "Context"], Union[None, Awaitable[None]]]
Segments = Sequence[Dict[str, Any]]


class PluginError(RuntimeError):
    """宿主协议或客户端连接错误（带错误码）。"""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        self.call_id = None
        self.status = None
        self.idempotency_key = None
        self.account_id = None


class Context:
    """交给处理函数的宿主操作句柄。"""

    def __init__(self, plugin: "Plugin") -> None:
        self._plugin = plugin

    async def reply(
        self,
        event: Event,
        text: Optional[str] = None,
        *,
        segments: Optional[Segments] = None,
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """回复触发该事件的会话。微信走业务 API；通用平台走 action.reply。"""
        if segments is None:
            if text is None: raise ValueError("either text or segments is required")
            segments = [text_segment(text)]
        if not event.event_id:
            raise ValueError("reply requires event_id")
        if event.platform and event.platform != "wechat":
            event.raw["_reply_index"] = event.raw.get("_reply_index", 0) + 1
            try:
                return await self._plugin._action("reply", event_id=event.event_id, platform=event.platform, segments=segments,
                    idempotency_key=idempotency_key or f"reply:{event.event_id}:{event.raw['_reply_index']}")
            except PluginError as exc:
                exc.account_id = event.account_id
                raise
        if event.platform == "wechat":
            event.raw["_reply_index"] = event.raw.get("_reply_index", 0) + 1
            return await self._plugin.wechat(event.account_id).send(event.peer, segments,
                idempotency_key=idempotency_key or f"reply:{event.event_id}:{event.raw['_reply_index']}",
                source_event_id=event.event_id)
        raise ValueError(f"unsupported reply platform: {event.platform or '<missing>'}")

    def wechat(self, account_id):
        return self._plugin.wechat(account_id)

    def calls(self, account_id, *, platform=None):
        return self._plugin.calls(account_id, platform=platform)

    async def send(
        self,
        account_id: str,
        to: str,
        text: Optional[str] = None,
        *,
        segments: Optional[Segments] = None,
        platform: str = "wechat",
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """主动发送默认微信（兼容语义），不沿用事件平台；其他平台必须显式传 platform。"""
        return await self._plugin.send(account_id, to, text=text, segments=segments,
                                       platform=platform, idempotency_key=idempotency_key)

    async def api(self, method: str, params: Optional[Dict[str, Any]] = None) -> Any:
        return await self._plugin.api(method, params)

    async def log(self, message: str, level: str = "info") -> None:
        await self._plugin.log(message, level)


class Plugin:
    """WS 插件主体：连接、订阅、分发。"""

    def __init__(
        self,
        plugin_id: str,
        *,
        title: Optional[str] = None,
        version: str = "0.1.0",
        description: str = "",
        events: Optional[Iterable[str]] = None,
        event_filter: Optional[Dict[str, Any]] = None,
        url: Optional[str] = None,
        token: Optional[str] = None,
        endpoint_file: Optional[str] = None,
        reconnect: bool = True,
        dedupe_size: int = 2048,
        max_concurrency: int = 32,
        request_timeout: Optional[float] = 70.0,
        handshake_timeout: float = 10.0,
    ) -> None:
        if not plugin_id or len(plugin_id) > 64 or any(c not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-" for c in plugin_id):
            raise ValueError("plugin_id must contain 1..64 ASCII letters, digits, dots, underscores or hyphens")
        self.plugin_id = plugin_id
        self.title = title or plugin_id
        self.version = version
        self.description = description
        self.event_filter = event_filter
        self.reconnect = reconnect

        self._explicit_url = url
        self._explicit_token = token
        self._endpoint_file = endpoint_file
        self._request_timeout = None if request_timeout is None else max(request_timeout, 0.0)

        self._handlers: Dict[str, List[Handler]] = {}
        self._subscribed = list(events) if events is not None else None

        self.host_version = ""
        self.host_events: List[str] = []

        self._ws: Optional[Any] = None
        self._pending: Dict[str, asyncio.Future] = {}
        self._seq = 0
        self._seen: "OrderedDict[str, None]" = OrderedDict()
        self._dedupe_size = max(dedupe_size, 0)
        self._context = Context(self)
        self._event_platform = ContextVar(f"lw_platform_{plugin_id}", default="telegram")
        self._closing = False
        self._max_concurrency = max(max_concurrency, 1)
        self._slots: Optional[asyncio.Semaphore] = None
        self._tasks: Set[asyncio.Task] = set()
        self._filters = []
        self.host_capabilities = frozenset()
        self._loop: Optional[asyncio.AbstractEventLoop] = None
        self._managed_session: Optional[asyncio.Task] = None
        self._connect_handlers: List[Callable] = []
        self._disconnect_handlers: List[Callable] = []
        self._initialization: Optional[asyncio.Task] = None
        self._connection_error: Optional[BaseException] = None
        self._session_running = False
        self._running = False
        if handshake_timeout <= 0:
            raise ValueError("handshake_timeout must be positive")
        self._handshake_timeout = handshake_timeout
        self._subscription_accepted = False
        self._hint_tail: Optional[asyncio.Task] = None
        self._durable_tail: Optional[asyncio.Task] = None
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            self._bind_loop(loop)

    def _bind_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        # Python 3.9 在构造时绑定 Event 和 Lock；同步入口随后会创建运行循环。
        if self._loop is loop:
            return
        if self._running or self._session_running or self._managed_session is not None:
            raise PluginError("already_connected", "plugin is active on another event loop")
        self._loop = loop
        self._ready = asyncio.Event()
        self._stopped = asyncio.Event()
        # 会话开始后暂缓事件分发，订阅确认和初始化完成后才放行。
        self._events_ready = asyncio.Event()
        self._events_ready.set()
        self._durable_lock = asyncio.Lock()
        self._hint_lock = asyncio.Lock()

    @property
    def host(self) -> HostInfo:
        return HostInfo(self.host_version, tuple(self.host_events), tuple(sorted(self.host_capabilities)))

    @property
    def connected(self) -> bool:
        return self._ws is not None and self._subscription_accepted

    def on_connect(self, handler=None):
        """注册每次连接/重连的初始化：handler(host, ctx)，也支持只接收 host。

        在订阅确认之后、事件处理之前执行，可以 await ctx.api 查询成员快照。
        回调运行在后台，不占用 RPC 接收循环；失败会断开连接，交给重连恢复。
        """
        return self._register_lifecycle(self._connect_handlers, handler)

    def on_disconnect(self, handler=None):
        """会话结束后通知 handler(error, ctx)；主动正常关闭时 error 为 None。"""
        return self._register_lifecycle(self._disconnect_handlers, handler)

    def _register_lifecycle(self, handlers, handler):
        if handler is not None:
            handlers.append(handler)
            return self
        def register(callback):
            handlers.append(callback)
            return callback
        return register

    async def _invoke_lifecycle(self, handlers, value):
        for handler in handlers:
            parameters = inspect.signature(handler).parameters
            result = handler(value) if len(parameters) == 1 else handler(value, self._context)
            if inspect.isawaitable(result):
                await result

    def _start_initialization(self):
        if self._initialization is not None:
            return
        self._subscription_accepted = True
        self._initialization = asyncio.create_task(self._initialize_connection())

    async def _initialize_connection(self):
        try:
            await self._invoke_lifecycle(self._connect_handlers, self.host)
            if self._ws is not None and not self._closing and self._connection_error is None:
                self._events_ready.set()
                self._ready.set()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            self._connection_error = exc
            LOGGER.exception("connection initialization failed")
            if self._ws is not None:
                await self._ws.close()

    def wechat(self, account_id):
        return Wechat(self, account_id)

    def telegram(self, account_id):
        return Telegram(self, account_id)

    def calls(self, account_id, *, platform=None):
        return Calls(self, account_id, self._event_platform.get() if platform is None else platform)

    def filter(self, handler):
        """显式参与微信过滤链；返回 plugin.stop(reason) 拦截后续插件。"""
        self._filters.append(handler)
        return handler

    @staticmethod
    def stop(reason=""):
        return {"stop": True, "reason": reason}

    # ── 注册处理函数 ──

    def on(
        self,
        event_name: str = MESSAGE_RECEIVED,
        handler: Optional[Handler] = None,
    ) -> Union["Plugin", Callable[[Handler], Handler]]:
        """注册事件处理函数，可叠加多个。

        直接传处理函数时返回自身以便链式调用，不传时当装饰器用：

            plugin.on("account.online", on_online).run()

            @plugin.on("account.online")
            async def on_online(event, ctx): ...
        """
        if event_name == MESSAGE_FILTER:
            raise ValueError("use plugin.filter for wechat.message.filter")
        if event_name not in ALL_EVENTS:
            raise ValueError(f"unknown event: {event_name}")

        if handler is not None:
            self._handlers.setdefault(event_name, []).append(handler)
            return self

        def decorator(func: Handler) -> Handler:
            self._handlers.setdefault(event_name, []).append(func)
            return func

        return decorator

    def on_message(
        self, handler: Optional[Handler] = None
    ) -> Union["Plugin", Callable[[Handler], Handler]]:
        """注册 `message.received` 处理函数，语义同 `on`。"""
        return self.on(MESSAGE_RECEIVED, handler)

    # ── 运行 ──

    @asynccontextmanager
    async def connect(self, *, timeout: float = 15.0):
        """主动调用场景：建立一次连接，握手/订阅成功后才进入 async with。

        接收循环在后台持续处理 RPC 回执；退出上下文自动断开并回收任务。
        本接口不会自动重连或重发业务请求。长期事件插件仍使用 run/run_async。
        同一个实例不能同时由 connect 和其他接收循环管理。
        """
        if timeout <= 0:
            raise ValueError("connect timeout must be positive")
        if self._managed_session is not None or self._session_running or self._running:
            raise PluginError("already_connected", "plugin already has an active session")
        self._bind_loop(asyncio.get_running_loop())
        self._closing = False
        self._stopped.clear()
        self._ready.clear()
        reader = asyncio.create_task(self._session())
        self._managed_session = reader
        ready = asyncio.create_task(self._ready.wait())
        try:
            done, _ = await asyncio.wait(
                {reader, ready}, timeout=timeout, return_when=asyncio.FIRST_COMPLETED
            )
            if reader in done:
                # 优先传播连接/握手错误，不能把一个已经关闭的会话当作可用连接。
                reader.result()
            elif ready not in done:
                raise PluginError("timeout", "host handshake or subscription timed out")
            else:
                ready.result()
            if reader in done or not self.connected:
                raise self._connection_error or PluginError("disconnected", "host closed connection before ready")
            yield self
        finally:
            ready.cancel()
            try:
                await self.close()
            finally:
                reader.cancel()
                await asyncio.gather(ready, reader, return_exceptions=True)
                self._managed_session = None

    def run(self) -> None:
        """阻塞运行，Ctrl-C 退出。"""
        try:
            asyncio.run(self.run_async())
        except KeyboardInterrupt:
            LOGGER.info("plugin stopped by user")

    async def run_async(self) -> None:
        """持续连接，按 1..30 秒退避；稳定连接一分钟后重置退避。"""
        if self._running or self._managed_session is not None or self._session_running:
            raise PluginError("already_connected", "plugin already has an active runner")
        loop = asyncio.get_running_loop()
        self._bind_loop(loop)
        self._running = True
        self._closing = False
        self._stopped.clear()
        backoff = 1.0
        try:
            while not self._closing:
                started = loop.time()
                try:
                    await self._session()
                except Exception as exc:
                    if self._closing:
                        break
                    LOGGER.warning("connection lost: %s", exc)
                if not self.reconnect or self._closing:
                    break
                if loop.time() - started > 60:
                    backoff = 1.0
                LOGGER.info("reconnecting in %.0fs", backoff)
                try:
                    await asyncio.wait_for(self._stopped.wait(), backoff)
                except asyncio.TimeoutError:
                    pass
                backoff = min(backoff * 2, 30.0)
        finally:
            self._running = False

    async def close(self) -> None:
        self._bind_loop(asyncio.get_running_loop())
        self._closing = True
        self._stopped.set()
        self._ready.clear()
        if self._ws is not None:
            await self._ws.close()
            self._ws = None
        await self._drain_tasks()

    async def _drain_tasks(self) -> None:
        """断线后取消在飞的处理任务：它们的 reply/api 已经无处投递。"""
        # 允许处理器调用 close，不能让任务取消并等待自身。
        tasks = [task for task in self._tasks if task is not asyncio.current_task()]
        self._tasks.difference_update(tasks)
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)

    # ── 会话 ──

    async def _session(self) -> None:
        if self._session_running:
            raise PluginError("already_connected", "plugin already has an active session")
        self._bind_loop(asyncio.get_running_loop())
        self._session_running = True
        self._ready.clear()
        self._events_ready.clear()
        self._connection_error = None
        self._subscription_accepted = False
        self._hint_tail = None
        self._durable_tail = None
        try:
            close_reason = await self._serve_session()
            if self._connection_error is not None:
                raise self._connection_error
            if not self._closing:
                self._connection_error = PluginError("disconnected", close_reason)
        except BaseException as exc:
            self._connection_error = exc
            raise
        finally:
            self._ready.clear()
            self._events_ready.clear()
            self._subscription_accepted = False
            self._ws = None
            self._fail_pending(self._disconnect_reason() or "connection closed")
            # 先摘除引用，再等待取消，防止关闭期间再次收到取消留下旧初始化状态。
            initialization, self._initialization = self._initialization, None
            try:
                if initialization is not None:
                    initialization.cancel()
                    await asyncio.gather(initialization, return_exceptions=True)
                await self._drain_tasks()
            finally:
                try:
                    await self._invoke_lifecycle(self._disconnect_handlers, None if self._closing else self._connection_error)
                except Exception:
                    LOGGER.exception("disconnect handler failed")
                finally:
                    self._session_running = False

    async def _serve_session(self) -> str:
        endpoint: Endpoint = load_endpoint(
            url=self._explicit_url,
            token=self._explicit_token,
            endpoint_file=self._endpoint_file,
        )
        self._slots = asyncio.Semaphore(self._max_concurrency)
        # websockets 12/13 使用 extra_headers，14/15 默认 asyncio 实现改名为
        # additional_headers。按公开签名适配，统一走 Header，避免日志泄露 URL token。
        parameters = inspect.signature(websockets.connect).parameters
        header_name = "additional_headers" if "additional_headers" in parameters else "extra_headers"
        connect_options: Dict[str, Any] = {header_name: {"Authorization": f"Bearer {endpoint.token}"}}
        # 本机 LW Tools 由回环地址访问，避免 websockets 15 将其交给系统代理。
        if "proxy" in parameters:
            try:
                loopback = ip_address(endpoint.host).is_loopback
            except ValueError:
                loopback = endpoint.host.rstrip(".").lower() == "localhost"
            if loopback:
                connect_options["proxy"] = None
        LOGGER.info("websocket opening: host=%s port=%s", endpoint.host, endpoint.port)
        async with websockets.connect(
            # CallResult preserves both data and raw: a 32 MiB download
            # appears twice after Base64 encoding in a single result frame.
            endpoint.url, max_size=128 * 1024 * 1024, open_timeout=self._handshake_timeout, **connect_options
        ) as ws:
            LOGGER.info("websocket open: local=%s remote=%s", ws.local_address, ws.remote_address)
            self._ws = ws
            self._fail_pending("connection restarted")
            hello: Dict[str, Any] = {
                "v": PROTOCOL_VERSION,
                "type": "hello",
                "plugin_id": self.plugin_id,
                "title": self.title,
                "version": self.version,
                "description": self.description,
            }
            await self._send(hello)
            deadline = asyncio.get_running_loop().time() + self._handshake_timeout
            while not self._subscription_accepted:
                try:
                    raw = await asyncio.wait_for(ws.recv(), max(0, deadline - asyncio.get_running_loop().time()))
                except asyncio.TimeoutError:
                    raise PluginError("timeout", "host handshake or subscription timed out") from None
                if isinstance(raw, str):
                    await self._dispatch_frame(json.loads(raw))
            try:
                while True:
                    raw = await ws.recv()
                    if isinstance(raw, str):
                        await self._dispatch_frame(json.loads(raw))
            except ConnectionClosedOK as exc:
                return str(exc)
            except ConnectionClosed as exc:
                raise PluginError("disconnected", str(exc)) from exc

    async def _dispatch_frame(self, frame: Dict[str, Any]) -> None:
        kind = frame.get("type")
        if kind == "hello.ok":
            await self._on_hello_ok(frame)
        elif kind == "event":
            self._on_event(frame)
        elif kind == "api.result":
            self._resolve_pending(frame)
        elif kind == "action.ack":
            self._resolve_pending(frame)
        elif kind == "subscribe.ok":
            LOGGER.info("subscribed: %s", frame.get("events"))
            self._start_initialization()
        elif kind == "error":
            # error.ref 是请求级失败，必须立即唤醒对应 Future，不能等到超时。
            if frame.get("ref") in self._pending:
                self._resolve_pending(frame)
                return
            if not self._ready.is_set():
                raise PluginError(frame.get("code") or "handshake_failed",
                                  frame.get("message") or "host rejected connection or subscription")
            LOGGER.warning("host error [%s] %s", frame.get("code"), frame.get("message"))
        elif kind == "bye":
            raise PluginError("disconnected", frame.get("reason") or "host closed connection")
        else:
            LOGGER.debug("ignoring unknown frame: %s", kind)

    async def _on_hello_ok(self, frame: Dict[str, Any]) -> None:
        self.host_capabilities = frozenset(frame.get("capabilities") or [])
        self.host_version = frame.get("host_version", "")
        self.host_events = list(frame.get("events") or [])
        LOGGER.info("connected to host %s", self.host_version)
        # 未指定 events 时按处理器推导；没有处理器则订阅空数组，与 Go 一致。
        # 不保留宿主握手后的默认消息订阅，避免主动调用插件无意接收全部消息。
        events = list(self._subscribed) if self._subscribed is not None else list(self._handlers)
        if self._filters: events.append(MESSAGE_FILTER)
        events = list(dict.fromkeys(events))
        unsupported = [name for name in events if name not in self.host_events]
        if unsupported:
            raise PluginError("unsupported_event", "宿主不支持事件：" + ", ".join(unsupported) + "；请更新宿主")
        payload: Dict[str, Any] = {"v": PROTOCOL_VERSION, "type": "subscribe", "events": events}
        if self.event_filter:
            payload["filter"] = self.event_filter
        await self._send(payload)

    def _on_event(self, frame: Dict[str, Any]) -> None:
        """把事件交给后台任务。

        绝对不能在这里 await 用户的处理函数：`ctx.reply` / `ctx.api` 的结果要靠
        接收循环读回来，处理函数一旦占住这个循环就会自己把自己饿死。
        """
        if len(self._tasks) >= _MAX_PENDING_EVENTS:
            # Stop receiving before dispatching any event after the gap.
            if self._connection_error is None:
                self._connection_error = PluginError("backpressure", "event queue is full; reconnect to replay durable events")
            raise self._connection_error
        event = Event(frame)
        if frame.get("cursor") is not None:
            task = asyncio.create_task(self._after_event(self._durable_tail, event, durable=True))
            self._durable_tail = task
        else:
            if self._is_duplicate(self._event_key(event)): return
            if event.name in (GROUP_REFRESH_HINT, SYNC_HINT):
                task = asyncio.create_task(self._after_event(self._hint_tail, event, durable=False))
                self._hint_tail = task
            else:
                task = asyncio.create_task(self._run_realtime(event))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _after_event(self, previous, event, *, durable):
        # 在接收帧时绑定前驱，而不是依赖任务取得 Lock 的先后顺序。
        # 初始化放行的瞬间，刚创建的任务可能先于已等待的任务得到调度。
        if previous is not None:
            await asyncio.shield(previous)
        if durable:
            await self._run_durable(event)
        else:
            await self._run_realtime(event)

    async def _run_durable(self, event):
        await self._events_ready.wait()
        # 按接收顺序确认，不能跨过失败或尚未完成的回调。
        async with self._durable_lock:
            if self._connection_error is not None:
                return
            marker = source_event.set(event.event_id)
            platform_marker = self._event_platform.set(event.platform)
            try:
                if event.name == MESSAGE_FILTER:
                    decision = None
                    for handler in self._filters:
                        decision = handler(event)
                        if inspect.isawaitable(decision): decision = await decision
                        if isinstance(decision, dict) and decision.get("stop"): break
                    await self.api("wechat.filters.decide", {"event_id": event.event_id, "stop": bool(isinstance(decision, dict) and decision.get("stop"))})
                elif self._event_key(event) not in self._seen:
                    await self._run_handlers(event, self._handlers.get(event.name, []))
                # 成功回调在 ACK 前记住；回执丢失后重连仅重发 ACK，不重复业务副作用。
                self._is_duplicate(self._event_key(event))
                await self.api("wechat.events.ack", {"cursor": event.raw["cursor"]})
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self._connection_error = exc
                LOGGER.exception("durable event failed; reconnect will replay %s", event.event_id)
                if self._ws is not None: await self._ws.close()
            finally:
                source_event.reset(marker)
                self._event_platform.reset(platform_marker)

    async def _run_realtime(self, event: Event):
        await self._events_ready.wait()
        if event.name not in (GROUP_REFRESH_HINT, SYNC_HINT):
            return await self._run_handlers(event, self._handlers.get(event.name, []))
        # 两类 Hint 共用顺序锁，避免群快照刷新交错覆盖。没有 cursor，绝不发送 ack。
        # 中断恢复依赖 on_connect 重新核对；其他实时消息保留原有并发策略。
        async with self._hint_lock:
            if self._connection_error is not None:
                return
            try:
                await self._run_handlers(event, self._handlers.get(event.name, []))
            except Exception as exc:
                self._connection_error = exc
                if self._ws is not None:
                    await self._ws.close()

    async def _run_handlers(self, event: Event, handlers: List[Handler]) -> None:
        assert self._slots is not None
        # 并发上限只是自保：真正的背压在宿主侧（队列满了先丢事件再断连）
        async with self._slots:
            for handler in handlers:
                platform_marker = self._event_platform.set(event.platform)
                source_marker = source_event.set(event.event_id)
                try:
                    parameters = inspect.signature(handler).parameters
                    result = handler(event) if len(parameters) == 1 else handler(event, self._context)
                    if inspect.isawaitable(result):
                        await result
                except asyncio.CancelledError:
                    raise
                except Exception:  # 普通实时消息隔离异常；可靠事件与群提示需要断线恢复。
                    diagnostic = (
                        f"WS 插件事件处理失败 plugin_id={self.plugin_id} "
                        f"event={event.name} event_id={event.event_id} "
                        f"account_id={event.account_id} handler={getattr(handler, '__qualname__', type(handler).__name__)}"
                    )
                    error = traceback.format_exc()
                    LOGGER.error("%s\n%s", diagnostic, error)
                    try:
                        # 同步到宿主日志，方便从插件页统一排障。
                        await self.log(f"{diagnostic}\n{error}", level="error")
                    except Exception:  # noqa: BLE001 - 连接已断时仍保留本地 traceback
                        LOGGER.debug("插件异常日志未能送达宿主 plugin_id=%s", self.plugin_id)
                    if event.raw.get("cursor") is not None or event.name in (GROUP_REFRESH_HINT, SYNC_HINT): raise
                finally:
                    self._event_platform.reset(platform_marker)
                    source_event.reset(source_marker)

    @staticmethod
    def _event_key(event: Event) -> str:
        # 通用与微信专用通道可能使用相同 ID，去重必须包含事件名。
        return f"{event.name}\0{event.event_id}" if event.event_id else ""

    def _is_duplicate(self, event_id: str) -> bool:
        if not event_id or self._dedupe_size == 0:
            return False
        if event_id in self._seen:
            return True
        self._seen[event_id] = None
        while len(self._seen) > self._dedupe_size:
            self._seen.popitem(last=False)
        return False

    # ── 出站 ──

    async def send(
        self,
        account_id: str,
        to: str,
        text: Optional[str] = None,
        *,
        segments: Optional[Segments] = None,
        platform: str = "wechat",
        idempotency_key: Optional[str] = None,
    ) -> Dict[str, Any]:
        """主动发送默认微信，即使位于其他平台回调中也不变；多平台发送须显式传 platform。"""
        if segments is None:
            if text is None: raise ValueError("either text or segments is required")
            segments = [text_segment(text)]
        if platform == "wechat":
            options = {} if idempotency_key is None else {"idempotency_key": idempotency_key}
            return await self.wechat(account_id).send(to, segments, **options)
        if platform:
            if not account_id or not to:
                raise ValueError("send requires account_id and to")
            return await self._action("send", account_id=account_id, to=to,
                                      platform=platform, segments=segments,
                                      idempotency_key=idempotency_key or new_key())
        raise ValueError(f"unsupported send platform: {platform}")

    async def _action(self, kind: str, *, segments: Segments, **target: str) -> Dict[str, Any]:
        target.setdefault("idempotency_key", new_key())
        action_id = self._next_id("act")
        frame = {"v": PROTOCOL_VERSION, "type": "action", "action_id": action_id,
                 "kind": kind, "segments": list(segments), **target}
        try:
            ack = await self._request(action_id, frame)
        except PluginError as exc:
            exc.idempotency_key = target["idempotency_key"]
            exc.account_id = target.get("account_id")
            raise
        if not ack.get("ok"):
            exc = PluginError(ack.get("code") or "internal", ack.get("message") or "action failed")
            exc.call_id, exc.status = ack.get("call_id"), ack.get("status")
            exc.idempotency_key = target["idempotency_key"]
            exc.account_id = target.get("account_id")
            raise exc
        return ack

    async def api(self, method: str, params: Optional[Dict[str, Any]] = None) -> Any:
        req_id = self._next_id("req")
        frame = {
            "v": PROTOCOL_VERSION,
            "type": "api.call",
            "req_id": req_id,
            "method": method,
            "params": params or {},
        }
        try:
            result = await self._request(req_id, frame)
        except PluginError as exc:
            exc.idempotency_key = (params or {}).get("options", {}).get("idempotency_key")
            exc.account_id = (params or {}).get("account_id")
            raise
        if not result.get("ok"):
            exc = PluginError(result.get("code") or "internal", result.get("message") or "api failed")
            exc.idempotency_key = (params or {}).get("options", {}).get("idempotency_key")
            exc.account_id = (params or {}).get("account_id")
            exc.call_id = result.get("call_id")
            exc.status = result.get("status")
            raise exc
        return result.get("data")

    async def log(self, message: str, level: str = "info") -> None:
        await self._send(
            {"v": PROTOCOL_VERSION, "type": "log", "level": level, "message": message}
        )

    # ── 底层 ──

    async def _request(self, req_id: str, frame: Dict[str, Any]) -> Dict[str, Any]:
        loop = asyncio.get_running_loop()
        future: asyncio.Future = loop.create_future()
        self._pending[req_id] = future
        try:
            await self._send(frame)
            if self._request_timeout is None:
                return await future
            return await asyncio.wait_for(future, timeout=self._request_timeout)
        except ConnectionClosed as exc:
            raise PluginError("disconnected", f"{exc}; query the original receipt") from exc
        except asyncio.TimeoutError as exc:
            raise PluginError(
                "timeout",
                f"request {req_id} timed out after {self._request_timeout:g}s",
            ) from exc
        except OSError as exc:
            raise PluginError("connection_error", "transport failed; query the original receipt") from exc
        finally:
            self._pending.pop(req_id, None)
            future.cancel()
            if not future.cancelled():
                # 发送协程和接收循环可能同时发现断线，取走未等待的 Future 异常。
                future.exception()

    def _resolve_pending(self, frame: Dict[str, Any]) -> None:
        key = frame.get("req_id") or frame.get("action_id") or frame.get("ref")
        if not key:
            return
        future = self._pending.get(key)
        if future is not None and not future.done():
            future.set_result(frame)

    def _fail_pending(self, reason: str) -> None:
        for future in self._pending.values():
            if not future.done():
                future.set_exception(PluginError("disconnected", f"{reason}; query the original receipt"))
        self._pending.clear()

    def _disconnect_reason(self) -> Optional[str]:
        error = self._connection_error
        if not self._closing and isinstance(error, PluginError) and error.code == "disconnected":
            return error.message
        return None

    async def _send(self, frame: Dict[str, Any]) -> None:
        if self._ws is None:
            reason = self._disconnect_reason()
            message = f"not connected ({reason}); request was not sent" if reason else "not connected; request was not sent"
            raise PluginError("disconnected", message)
        await self._ws.send(json.dumps(frame, ensure_ascii=False))

    def _next_id(self, prefix: str) -> str:
        self._seq += 1
        return f"{prefix}-{self._seq}"
