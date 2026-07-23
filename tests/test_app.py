import json
import tempfile
import threading
import unittest
from http.client import HTTPConnection
from pathlib import Path

from app import NunchakuServer
from nunchaku_score.service import MatchService


class ProjectCloseEndpointTests(unittest.TestCase):
    def test_close_endpoint_acknowledges_then_stops_server(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MatchService(Path(directory))
            server = NunchakuServer(("127.0.0.1", 0), service)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                connection = HTTPConnection("127.0.0.1", server.server_port, timeout=2)
                connection.request("POST", "/api/project/close", body=b"{}", headers={"Content-Type": "application/json"})
                response = connection.getresponse()
                self.assertEqual(response.status, 202)
                self.assertTrue(json.loads(response.read())["closing"])
                thread.join(timeout=2)
                self.assertFalse(thread.is_alive())
            finally:
                server.server_close()
                service.close()


class AthleteTemplateEndpointTests(unittest.TestCase):
    def test_csv_template_is_downloadable(self):
        with tempfile.TemporaryDirectory() as directory:
            service = MatchService(Path(directory))
            server = NunchakuServer(("127.0.0.1", 0), service)
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                connection = HTTPConnection("127.0.0.1", server.server_port, timeout=2)
                connection.request("GET", "/api/athletes/template.csv")
                response = connection.getresponse()
                body = response.read().decode("utf-8-sig")
                self.assertEqual(response.status, 200)
                self.assertIn("match_number,corner,athlete_name,club_name", body)
                self.assertIn("1,Red,Nguyen Van A,CLB Sao Mai", body)
                self.assertIn("2,Blue,Pham Thi D,CLB Hoa Sen", body)
                self.assertIn("attachment", response.getheader("Content-Disposition", ""))
            finally:
                server.shutdown()
                thread.join(timeout=2)
                server.server_close()
                service.close()
