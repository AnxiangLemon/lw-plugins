use std::{fs, time::Duration};

use futures_util::{SinkExt, StreamExt};
use lw_plugin_client::{ConnectOptions, Endpoint, Manifest, Plaintext, Session, Subscription};
use serde_json::{Value, json};
use tokio::{net::TcpListener, time::timeout};
use tokio_tungstenite::{accept_hdr_async, tungstenite::Message};

fn contract() -> Value {
    serde_json::from_str(include_str!("../../go/testdata/sdk-contract.json")).unwrap()
}

#[test]
fn shared_protocol_and_event_catalog() {
    use lw_plugin_client::{PROTOCOL_VERSION, events::*};
    let fixture = contract();
    assert_eq!(fixture["event"]["v"], PROTOCOL_VERSION);
    let mut names = [
        MESSAGE_RECEIVED,
        MESSAGE_SENT,
        ACCOUNT_ONLINE,
        ACCOUNT_OFFLINE,
        WECHAT_MESSAGE_RECEIVED,
        WECHAT_MESSAGE_SENT,
        WECHAT_MESSAGE_OBSERVED,
        WECHAT_MESSAGE_FILTER,
        WECHAT_CALL_UPDATED,
        WECHAT_GROUP_REFRESH_HINT,
        WECHAT_SYNC_HINT,
        TELEGRAM_CALLBACK_QUERY,
        TELEGRAM_EDITED_MESSAGE,
        TELEGRAM_MY_CHAT_MEMBER,
        TELEGRAM_CHAT_MEMBER,
        TELEGRAM_CHAT_JOIN_REQUEST,
        TELEGRAM_MESSAGE_REACTION,
    ];
    let mut expected: Vec<&str> = fixture["events"]
        .as_array()
        .unwrap()
        .iter()
        .map(|name| name.as_str().unwrap())
        .collect();
    expected.sort_unstable();
    names.sort_unstable();
    assert_eq!(names.as_slice(), expected);
}

#[test]
fn endpoint_policy_and_discovery() {
    let local = Plaintext::Loopback;
    assert!(Endpoint::new("ws://[::1]:26810", "mock-token", local).is_ok());
    assert!(Endpoint::new("wss://example.test/ws", "Bearer mock-token", local).is_ok());
    assert!(Endpoint::new("ws://192.168.1.2", "mock-token", local).is_err());
    assert!(Endpoint::new("ws://192.168.1.2", "mock-token", Plaintext::PrivateIpv4).is_ok());
    assert!(Endpoint::new("ws://127.0.0.1?token=mock-token", "mock-token", local).is_err());
    assert!(Endpoint::new("ws://127.0.0.1", "bad\r\nheader", local).is_err());

    let file = tempfile::NamedTempFile::new().unwrap();
    fs::write(
        file.path(),
        r#"{"host":"::1","port":26810,"token":"mock-token","protocol_version":2}"#,
    )
    .unwrap();
    assert!(Endpoint::from_file(file.path(), local).is_ok());
}

#[tokio::test]
#[allow(clippy::result_large_err)]
async fn session_negotiates_and_routes_frames() {
    timeout(Duration::from_secs(5), async {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let port = listener.local_addr().unwrap().port();
        let file = tempfile::NamedTempFile::new().unwrap();
        fs::write(
            file.path(),
            json!({"port":port,"token":"bearer mock-token"}).to_string(),
        )
        .unwrap();
        let host = tokio::spawn(async move {
            let (stream, _) = listener.accept().await.unwrap();
            let mut ws = accept_hdr_async(
                stream,
                |request: &tokio_tungstenite::tungstenite::handshake::server::Request, response| {
                    assert_eq!(request.headers()["authorization"], "Bearer mock-token");
                    assert!(request.uri().query().is_none());
                    Ok(response)
                },
            )
            .await
            .unwrap();
            let hello: Value =
                serde_json::from_str(ws.next().await.unwrap().unwrap().to_text().unwrap()).unwrap();
            assert_eq!(
                hello,
                json!({"v":2,"type":"hello","plugin_id":"rust-test","title":"Test","version":"0.1.0"})
            );
            ws.send(Message::Ping(vec![1, 2, 3])).await.unwrap();
            assert_eq!(
                ws.next().await.unwrap().unwrap(),
                Message::Pong(vec![1, 2, 3])
            );
            ws.send(Message::Text(
                json!({"v":2,"type":"hello.ok","host_version":"test"}).to_string(),
            ))
            .await
            .unwrap();
            let subscribe: Value =
                serde_json::from_str(ws.next().await.unwrap().unwrap().to_text().unwrap()).unwrap();
            assert_eq!(
                subscribe,
                json!({"v":2,"type":"subscribe","events":["message.received","message.sent"],"filter":{"platforms":["wechat"]}})
            );
            for id in ["early-1", "early-2"] {
                let event = json!({"v":2,"type":"event","event":"message.received","event_id":id});
                ws.send(Message::Text(event.to_string())).await.unwrap();
            }
            ws.send(Message::Text(
                json!({"v":2,"type":"subscribe.ok","events":["message.received","message.sent"]}).to_string(),
            ))
            .await
            .unwrap();
            let fixture = contract();
            let rpc = fixture["rpc"].as_array().unwrap();
            let info: Value =
                serde_json::from_str(ws.next().await.unwrap().unwrap().to_text().unwrap()).unwrap();
            assert_eq!(info["method"], "telegram.call");
            assert!(rpc.contains(&info["method"]));
            assert_eq!(info["params"], json!({"account_id":"test-bot","method":"getMe","params":{}}));
            let call: Value =
                serde_json::from_str(ws.next().await.unwrap().unwrap().to_text().unwrap()).unwrap();
            assert_eq!(call["v"], 2);
            assert_eq!(call["type"], "api.call");
            assert_eq!(call["method"], "telegram.download_file");
            assert!(rpc.contains(&call["method"]));
            assert_eq!(call["params"], json!({"account_id":"test-bot","file_id":"test-file"}));
            let download = "A".repeat(5 * 1024 * 1024);
            for frame in [
                fixture["event"].clone(),
                json!({"v":2,"type":"api.result","req_id":info["req_id"],"ok":true,"data":{"id":42}}),
                json!({"v":2,"type":"api.result","req_id":call["req_id"],"ok":true,"data":{"base64":download,"receipt":fixture["result"]}}),
            ] {
                ws.send(Message::Text(frame.to_string())).await.unwrap();
            }
            ws.close(None).await.unwrap();
        });

        let endpoint = Endpoint::from_file(file.path(), Plaintext::Loopback).unwrap();
        let mut session = Session::connect(
            &endpoint,
            Manifest {
                id: "rust-test",
                title: "Test",
                version: "0.1.0",
            },
            Subscription {
                events: &["message.received", "message.sent"],
                filter: Some(json!({"platforms":["wechat"]})),
            },
            ConnectOptions::default(),
        )
        .await
        .unwrap();
        assert_eq!(session.hello()["host_version"], "test");
        let info = session
            .send_telegram_call("test-bot", "getMe", json!({}))
            .await
            .unwrap();
        let request = session
            .send_telegram_download_file("test-bot", "test-file")
            .await
            .unwrap();
        assert!(!request.is_empty());
        for id in ["early-1", "early-2"] {
            let event = session.recv().await.unwrap().unwrap();
            assert_eq!(event["event_id"], id);
        }
        let event = session.recv().await.unwrap().unwrap();
        assert_eq!(event["type"], "event");
        assert_eq!(event, contract()["event"]);
        assert_eq!(event["future"]["value"].as_u64(), Some(u64::MAX));
        let bot = session.recv().await.unwrap().unwrap();
        assert_eq!(bot["req_id"], info);
        assert_eq!(bot["data"]["id"], 42);
        let result = session.recv().await.unwrap().unwrap();
        assert_eq!(result["req_id"], request);
        assert_eq!(result["data"]["receipt"], contract()["result"]);
        assert_eq!(result["data"]["base64"].as_str().unwrap().len(), 5 * 1024 * 1024);
        assert!(session.recv().await.is_err());
        host.await.unwrap();
    })
    .await
    .unwrap();
}

#[tokio::test]
async fn subscription_event_buffer_has_count_and_byte_limits() {
    let event =
        json!({"v":2,"type":"event","event":"message.received","event_id":"early"}).to_string();
    for (count, max_message_size) in [(257, 1024 * 1024), (2, event.len() + 1)] {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = format!("ws://{}", listener.local_addr().unwrap());
        let event = event.clone();
        let host = tokio::spawn(async move {
            let (stream, _) = listener.accept().await.unwrap();
            let mut ws = tokio_tungstenite::accept_async(stream).await.unwrap();
            ws.next().await.unwrap().unwrap();
            ws.send(Message::Text(json!({"type":"hello.ok"}).to_string()))
                .await
                .unwrap();
            ws.next().await.unwrap().unwrap();
            for _ in 0..count {
                ws.send(Message::Text(event.clone())).await.unwrap();
            }
            let _ = ws.next().await;
        });
        let endpoint = Endpoint::new(&address, "mock-token", Plaintext::Loopback).unwrap();
        let result = Session::connect(
            &endpoint,
            Manifest {
                id: "rust-test",
                title: "Test",
                version: "0.1.0",
            },
            Subscription {
                events: &["message.received"],
                filter: None,
            },
            ConnectOptions {
                handshake_timeout: Duration::from_secs(2),
                max_message_size,
            },
        )
        .await;
        let Err(error) = result else {
            panic!("subscription accepted after overflowing the event buffer");
        };
        assert!(
            error.to_string().contains("订阅确认前的事件超出缓冲上限"),
            "{error:#}"
        );
        host.await.unwrap();
    }
}

#[tokio::test]
async fn handshake_reports_server_bye_reason() {
    for after_hello in [false, true] {
        let listener = TcpListener::bind("127.0.0.1:0").await.unwrap();
        let address = format!("ws://{}", listener.local_addr().unwrap());
        let host = tokio::spawn(async move {
            let (stream, _) = listener.accept().await.unwrap();
            let mut ws = tokio_tungstenite::accept_async(stream).await.unwrap();
            ws.next().await.unwrap().unwrap();
            if after_hello {
                ws.send(Message::Text(json!({"type":"hello.ok"}).to_string()))
                    .await
                    .unwrap();
                ws.next().await.unwrap().unwrap();
            }
            let bye = json!({"type":"bye","reason":"server stopped"});
            ws.send(Message::Text(bye.to_string())).await.unwrap();
            let _ = ws.next().await;
        });
        let endpoint = Endpoint::new(&address, "mock-token", Plaintext::Loopback).unwrap();
        let result = timeout(
            Duration::from_secs(2),
            Session::connect(
                &endpoint,
                Manifest {
                    id: "rust-test",
                    title: "Test",
                    version: "0.1.0",
                },
                Subscription {
                    events: &[],
                    filter: None,
                },
                ConnectOptions::default(),
            ),
        )
        .await
        .expect("bye must be handled before the handshake timeout");
        let Err(error) = result else {
            panic!("handshake succeeded after bye");
        };
        assert!(error.to_string().contains("server stopped"), "{error:#}");
        host.await.unwrap();
    }
}
