class ParseVisEdgeCaseTests(unittest.TestCase):
    """Regression tests for parse_vis() edge cases."""
    
    def test_parse_vis_handles_blank_lines(self):
        """Blank lines should be skipped without affecting ignored_lines count."""
        text = "VIS-001: First\n\n\nVIS-002: Second\n"
        result = app.parse_vis(text)
        self.assertEqual(len(result["requests"]), 2)
        self.assertEqual(result["ignored_lines"], 0)
        self.assertEqual([r["vis"] for r in result["requests"]], ["VIS-001", "VIS-002"])
    
    def test_parse_vis_ignores_prose_and_headers(self):
        """Ordinary prose and header text should be ignored."""
        text = "VIS Image Studio Request List\n========================\nPlease review these requests carefully.\nVIS-001: Valid request\n"
        result = app.parse_vis(text)
        self.assertEqual(len(result["requests"]), 1)
        self.assertEqual(result["requests"][0]["vis"], "VIS-001")
        # Non-VIS lines without VIS pattern should not increment ignored_lines
        self.assertEqual(result["ignored_lines"], 0)
    
    def test_parse_vis_counts_malformed_vis_like_lines(self):
        """Malformed VIS-like lines (e.g., VISxyz or VIS- with no number) should increment ignored_lines."""
        text = "VISxyz: Invalid\nVIS-: Missing number\nVIS-001: Valid\n"
        result = app.parse_vis(text)
        self.assertEqual(len(result["requests"]), 1)
        self.assertEqual(result["requests"][0]["vis"], "VIS-001")
        # Lines matching VIS pattern but malformed should be counted
        self.assertTrue(result["ignored_lines"] >= 2)
    
    def test_parse_vis_handles_valid_entries_with_various_formats(self):
        """parse_vis should handle VIS-001, VIS_002, VIS 003 formats correctly."""
        text = "VIS-001: Format one\nVIS_002: Format two\nVIS 003: Format three\n"
        result = app.parse_vis(text)
        self.assertEqual(len(result["requests"]), 3)
        self.assertEqual([r["vis"] for r in result["requests"]], ["VIS-001", "VIS-002", "VIS-003"])
        self.assertEqual([r["request"] for r in result["requests"]], ["Format one", "Format two", "Format three"])
    
    def test_parse_vis_handles_empty_request_text(self):
        """VIS entries with empty request text should be ignored."""
        text = "VIS-001:\nVIS-002: Valid request\n"
        result = app.parse_vis(text)
        # Only VIS-002 should be in requests; VIS-001 with empty request is ignored
        valid_requests = [r for r in result["requests"] if r["vis"] == "VIS-002"]
        self.assertEqual(len(valid_requests), 1)
        self.assertTrue(result["ignored_lines"] >= 1)


class ParseEndpointTests(unittest.TestCase):
    """Regression tests for /parse endpoint."""
    
    def setUp(self):
        self.client = TestClient(app.app)
    
    def test_parse_endpoint_returns_valid_structure(self):
        """POST /parse with valid VIS text should return correct structure."""
        payload = {"text": "VIS-001: Test request\nVIS-002: Another request\n"}
        response = self.client.post("/parse", json=payload)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("requests", data)
        self.assertIn("duplicates", data)
        self.assertIn("ignored_lines", data)
        self.assertEqual(len(data["requests"]), 2)
    
    def test_parse_endpoint_handles_empty_text(self):
        """POST /parse with empty text should return empty results."""
        payload = {"text": ""}
        response = self.client.post("/parse", json=payload)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertEqual(len(data["requests"]), 0)
        self.assertEqual(data["ignored_lines"], 0)


class UploadTxtEndpointTests(unittest.TestCase):
    """Regression tests for /upload-txt endpoint."""
    
    def setUp(self):
        self.client = TestClient(app.app)
    
    def test_upload_txt_parses_valid_file(self):
        """POST /upload-txt with valid .txt file should parse VIS entries."""
        content = "VIS-001: Upload test one\nVIS-002: Upload test two\n"
        files = {"file": ("test.txt", io.BytesIO(content.encode("utf-8")), "text/plain")}
        response = self.client.post("/upload-txt", files=files)
        self.assertEqual(response.status_code, 200)
        data = response.json()
        self.assertIn("text", data)
        self.assertIn("requests", data)
        self.assertEqual(len(data["requests"]), 2)
    
    def test_upload_txt_rejects_non_txt_file(self):
        """POST /upload-txt with non-.txt file should return 400 error."""
        files = {"file": ("test.pdf", io.BytesIO(b"fake pdf"), "application/pdf")}
        response = self.client.post("/upload-txt", files=files)
        self.assertEqual(response.status_code, 400)
        self.assertIn("detail", response.json())
