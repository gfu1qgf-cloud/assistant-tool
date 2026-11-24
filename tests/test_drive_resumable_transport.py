import json
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from model.GoogleAccounts import _load_account_service


class DriveResumableTransportTests(unittest.TestCase):
    def test_managed_drive_returns_308_without_location_to_upload_sdk(self):
        import httplib2
        from google.auth.credentials import AnonymousCredentials
        from googleapiclient.http import MediaInMemoryUpload

        manager = SimpleNamespace(file=SimpleNamespace(path='fake-google-account-store'))
        with patch('model.GoogleAccounts._credentials',return_value=AnonymousCredentials()):
            drive = _load_account_service('fake',('drive','v3'),manager=manager)
        request = drive.files().create(body={'name':'test.mp4'},
            media_body=MediaInMemoryUpload(b'12345678','video/mp4',chunksize=4,resumable=True))
        transport = request.http.http
        self.assertEqual(transport.timeout,30)
        self.assertIn(307,transport.redirect_codes)
        self.assertNotIn(308,transport.redirect_codes)
        sent = []

        def response(_connection, _uri, method, body, headers):
            sent.append((method,{key.lower():value for key,value in headers.items()}.get('content-range')))
            if len(sent)==1:
                return httplib2.Response({'status':'200','location':'https://www.googleapis.com/upload/test'}),b''
            if len(sent)==2:
                return httplib2.Response({'status':'308','range':'bytes=0-3'}),b''
            return httplib2.Response({'status':'200','content-type':'application/json'}),json.dumps({'id':'fake-file'}).encode()

        with patch.object(transport,'_conn_request',side_effect=response):
            status, result=request.next_chunk()
            self.assertIsNone(result)
            self.assertEqual(status.progress(),.5)
            _, result=request.next_chunk()
        self.assertEqual(result,{'id':'fake-file'})
        self.assertEqual(sent[-2:],[('PUT','bytes 0-3/8'),('PUT','bytes 4-7/8')])
