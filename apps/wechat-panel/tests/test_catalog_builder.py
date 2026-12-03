"""Public method catalog generation without host source checkouts."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

TOOLS_DIR = Path(__file__).resolve().parents[1] / "tools"
sys.path.insert(0, str(TOOLS_DIR))
from build_wechat_panel_catalog import build, sample


def swagger():
    return {
        "paths": {
            "/api/Group/SetName": {
                "post": {
                    "parameters": [{"in": "body", "schema": {"$ref": "#/definitions/Name"}}],
                    "responses": {"200": {"description": "ok"}},
                }
            },
            "/api/Login": {"post": {}},
        },
        "definitions": {
            "Name": {
                "type": "object",
                "required": ["chatRoomId", "authorization"],
                "properties": {
                    "chatRoomId": {"type": "string"},
                    "content": {"type": "string"},
                    "authorization": {"type": "string"},
                    "access_token": {"type": "string"},
                },
            }
        },
    }


METHODS = [{"name": "group.set_name", "path": "/api/Group/SetName"}]


class CatalogBuilderTests(unittest.TestCase):
    def test_examples_use_valid_enum_values_and_preserve_explicit_defaults(self):
        self.assertEqual(sample({'type':'string','enum':['add','delete','top']}), 'add')
        self.assertEqual(sample({'type':'integer','enum':[1,2]}), 1)
        self.assertIs(sample({'type':'boolean','enum':[True,False],'default':False}), False)
        self.assertEqual(sample({'type':'string','enum':['add','delete'],'example':'delete'}), 'delete')

    def test_response_schema_preserves_base64_and_dynamic_business_objects(self):
        spec = swagger()
        spec['paths']['/api/Group/SetName']['post']['responses']['200']['schema'] = {
            'allOf':[
                {'$ref':'#/definitions/Envelope'},
                {'type':'object','properties':{'data':{'$ref':'#/definitions/Page'}}},
            ],
        }
        spec['definitions']['Envelope'] = {'type':'object','required':['code'],'properties':{
            'code':{'type':'integer'}, 'message':{'type':'string'}, 'data':{},
        }}
        spec['definitions']['Page'] = {'type':'object','properties':{
            'reqBuff':{'type':'string','format':'byte'},
            'response':{'type':'object'},
        }}
        method = build(METHODS, spec, 'swagger.json')['methods'][0]
        data = method['response_schema']['properties']['data']
        self.assertEqual(method['response_schema']['required'], ['code'])
        self.assertEqual(method['response_schema']['properties']['code'], {'type':'integer'})
        self.assertEqual(data['properties']['reqBuff'], {'type':'string','format':'byte'})
        self.assertEqual(data['properties']['response'], {'type':'object'})
        self.assertNotIn('$ref', json.dumps(method['response_schema']))

    def test_public_methods_limit_scope_and_remove_host_credentials(self):
        result = build(METHODS, swagger(), "swagger.json")
        self.assertEqual(result["counts"], {"business": 1, "total": 1})
        method = result["methods"][0]
        self.assertEqual(method["name"], "group.set_name")
        self.assertEqual(set(method["schema"]["properties"]), {"chatRoomId", "content"})
        self.assertEqual(method["schema"]["required"], ["chatRoomId"])
        self.assertFalse(method["schema"]["additionalProperties"])
        self.assertEqual(method["example"]["chatRoomId"], "example@chatroom")

    def test_missing_documentation_identifies_the_method(self):
        with self.assertRaisesRegex(ValueError, "Missing POST documentation for group.set_name"):
            build(METHODS, {"paths": {}}, "swagger.json")

    def test_duplicate_method_names_are_rejected(self):
        with self.assertRaisesRegex(ValueError, "Duplicate public method: group.set_name"):
            build(METHODS * 2, swagger(), "swagger.json")

    def test_finder_dynamic_path_preserves_free_form_requests_and_allof_context(self):
        spec = {
            'info': {'version':'1.0.10'},
            'paths': {'/Finder/Invoke/{operation}': {'post': {
                'parameters': [{'in':'body','schema':{'$ref':'#/definitions/Invoke'}}]
            }}},
            'definitions': {
                'Invoke': {'type':'object','properties': {
                    'operation': {'type':'string'},
                    'request': {'type':'object'},
                    'transferContext': {'description':'context','allOf':[{'$ref':'#/definitions/Context'}]},
                }},
                'Context': {'type':'object','properties': {'finderBaseRequest': {'type':'object'}}},
            },
        }
        result = build([{'name':'finder.invoke','path':'/Finder/Invoke/{operation}'}], spec, 'swagger.json')
        method = result['methods'][0]
        self.assertEqual(result['server_version'], '1.0.10')
        self.assertIn('operation', method['schema']['required'])
        self.assertNotIn('additionalProperties', method['schema']['properties']['request'])
        self.assertEqual(method['schema']['properties']['transferContext']['type'], 'object')
        self.assertNotIn('$ref', json.dumps(method['schema']))

    def test_cli_works_with_only_public_json_inputs(self):
        with tempfile.TemporaryDirectory() as directory:
            work = Path(directory)
            methods = work / "methods.json"
            spec = work / "swagger.json"
            output = work / "catalog.json"
            methods.write_text(json.dumps({"methods": METHODS}), encoding="utf-8")
            spec.write_text(json.dumps(swagger()), encoding="utf-8")
            subprocess.run([
                sys.executable, str(TOOLS_DIR / "build_wechat_panel_catalog.py"),
                "--methods-file", str(methods), "--docs-file", str(spec), "--output", str(output),
            ], cwd=work, check=True, capture_output=True)
            result = json.loads(output.read_text(encoding="utf-8"))
            self.assertEqual(result["source"], "swagger.json")
            self.assertEqual(result["methods"][0]["name"], "group.set_name")


if __name__ == "__main__":
    unittest.main()
