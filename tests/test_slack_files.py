import base64
from io import BytesIO
import json
from pathlib import Path
import runpy
import shutil
import tempfile
import unittest
from unittest.mock import patch
from zipfile import ZipFile

IMAGES = Path(__file__).resolve().parents[1] / 'images'
http = runpy.run_path(str(IMAGES / 'mcp_http.py'))
live = runpy.run_path(str(IMAGES / 'mcp.py'))


def document(parts):
    buf = BytesIO()
    with ZipFile(buf, 'w') as archive:
        for name, text in parts.items():
            archive.writestr(name, text)
    return buf.getvalue()


def resource(name, data, **page):
    return {'type': 'resource', '_meta': {'fen/document': page},
            'resource': {'uri': 'file:///' + name, 'blob': base64.b64encode(data).decode()}}


def pdf():
    stream = b'BT /F1 14 Tf 50 120 Td (Meeting notes) Tj ET'
    objects = [b'<< /Type /Catalog /Pages 2 0 R >>',
               b'<< /Type /Pages /Kids [3 0 R] /Count 1 >>',
               b'<< /Type /Page /Parent 2 0 R /MediaBox [0 0 300 300] /Contents 4 0 R '
               b'/Resources << /Font << /F1 5 0 R >> >> >>',
               b'<< /Length %d >>\nstream\n' % len(stream) + stream + b'\nendstream',
               b'<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>']
    data = b'%PDF-1.4\n'
    offsets = []
    for i, obj in enumerate(objects, 1):
        offsets.append(len(data))
        data += b'%d 0 obj\n' % i + obj + b'\nendobj\n'
    start = len(data)
    data += b'xref\n0 6\n0000000000 65535 f \n'
    data += b''.join(b'%010d 00000 n \n' % offset for offset in offsets)
    return data + b'trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n%d\n%%%%EOF' % start


class SlackFiles(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.bridge = http['Bridge']('slack_user', 'test', output=self.root / 'files', roots=(self.root,))

    def test_live_grant_uses_same_file_handling(self):
        config = self.root / 'client.json'
        config.write_text(json.dumps({'token': 'agent-key', 'mcps': ['slack_user']}))
        adapter = live['Bridge'](config)
        adapter.file_bridges['slack_user'] = self.bridge
        data = bytes(range(256))
        (self.root / 'in.bin').write_bytes(data)
        calls = []

        def post(message):
            calls.append(message)
            if 'id' not in message:
                return
            result = {}
            if message['method'] == 'tools/list':
                result = {'tools': [{'name': 'upload_file', 'inputSchema': {'properties': {
                    'content_base64': {'type': 'string', 'contentEncoding': 'base64'}}}}]}
            if message['method'] == 'tools/call':
                result = {'content': [{'type': 'text', 'text': '{"id":"F123"}'}, resource('report.bin', data)]}
            yield {'id': message['id'], 'result': result}

        def call(action, **kwargs):
            return adapter.handle({'method': 'tools/call', 'params': {'name': action, 'arguments': {
                'server': 'slack_user', **kwargs}}})

        with patch.object(self.bridge, 'post', post):
            # A live tool can also be called before listing its schema.
            for _ in range(2):
                call('call_tool', name='upload_file', arguments={'read_from': {'content_base64': 'in.bin'}})
                self.assertEqual(calls[-1]['params']['arguments'], {'content_base64': base64.b64encode(data).decode()})
                schema = json.loads(call('list_tools')['content'][0]['text'])['tools'][0]['inputSchema']
                self.assertIn('read_from', schema['properties'])
                self.assertIn('save_to', schema['properties'])
            reply = call('call_tool', name='download_file', arguments={'file_id': 'F123', 'save_to': 'out.bin'})
            self.assertEqual(calls[-1]['params']['arguments'], {'file_id': 'F123'})
            self.assertEqual((self.root / 'out.bin').read_bytes(), data)
            self.assertNotIn('blob', json.dumps(reply))
            before = len(calls)
            denied = call('call_tool', name='upload_file', arguments={'read_from': {'content_base64': '/etc/passwd'}})
            self.assertTrue(denied['isError'])
            self.assertEqual(len(calls), before)
            config.write_text(json.dumps({'mcps': []}))
            with self.assertRaisesRegex(ValueError, 'not granted'):
                call('call_tool', name='download_file', arguments={})
            self.assertFalse(adapter.file_bridges)

    def test_batches_and_failures(self):
        dest = self.root / 'batch'
        reply = self.bridge.present({'content': [resource('F123-a.txt', b'hello')]}, 'download_files', dest)
        self.assertNotIn('hello', json.dumps(reply))
        item = dest / 'F123-a.txt'
        self.assertEqual(item.read_bytes(), b'hello')
        error = {'isError': True, 'content': [{'type': 'text', 'text': 'failed'}]}
        self.assertEqual(self.bridge.present(error, 'download_file', item), error)
        self.assertEqual(item.read_bytes(), b'hello')
        (dest / 'F999-link').symlink_to(self.root.parent / 'outside')
        with self.assertRaisesRegex(ValueError, 'must be under'):
            self.bridge.present({'content': [resource('F123-a.txt', b'changed'), resource('F999-link', b'bad')]},
                                'download_files', dest)
        self.assertEqual(item.read_bytes(), b'hello')
        (self.root / 'files').symlink_to(self.root.parent)
        with self.assertRaisesRegex(ValueError, 'must be under'):
            self.bridge.present({'content': [resource('test.bin', b'bad')]}, 'download_file', None)

    def test_office_previews_pagination_and_binary_fallback(self):
        docs = {
            'sample.docx': {'word/document.xml': '<doc><p><r><t>Meeting notes</t></r></p></doc>'},
            'sample.pptx': {'ppt/presentation.xml': '', 'ppt/slides/slide2.xml': '<s><p>Meeting notes</p></s>'},
            'sample.odt': {'content.xml': '<doc><p>Meeting notes</p></doc>'},
            'sample.xlsx': {'xl/workbook.xml': '', 'xl/sharedStrings.xml': '<sst><si><t>Meeting notes</t></si></sst>',
                            'xl/worksheets/sheet1.xml': '<s><row><c r="A1" t="s"><v>0</v></c></row></s>'},
        }
        for name, parts in docs.items():
            data = document(parts)
            meta = {'type': 'text', 'text': '{"id":"F123"}'}
            result = self.bridge.present({'content': [meta, resource(name, data)]}, 'read_file', None)
            preview = json.loads(result['content'][0]['text'])
            self.assertIn('Meeting notes', preview['text'])
            self.assertEqual(preview['file'], {'id': 'F123'})
        page = http['document_text'](document(docs['sample.docx']), {'offset': 2, 'limit': 3})
        self.assertEqual((page['text'], page['next_offset']), ('eti', 5))
        self.assertIsNone(http['document_text'](b'PK\x03\x04not-a-zip', {}))
        self.bridge.present({'content': [resource('test.bin', b'\x00binary')]}, 'read_file', None)
        self.assertEqual(next((self.root / 'files/slack_user').glob('*-test.bin')).read_bytes(), b'\x00binary')

    @unittest.skipUnless(shutil.which('pdftotext'), 'requires poppler-utils')
    def test_pdf(self):
        self.assertIn('Meeting notes', http['document_text'](pdf(), {})['text'])
