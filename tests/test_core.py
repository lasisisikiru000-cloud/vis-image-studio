import io
import sys
import unittest
import zipfile
import requests
from unittest.mock import patch
from pathlib import Path

from PIL import Image, ImageDraw
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import app


class ParseTests(unittest.TestCase):
    def test_parse_vis_lines_and_normalize(self):
        result = app.parse_vis(
            "VIS-001: Claudia Lawrence leaving work\n"
            "VIS_002 | York street at night\n"
            "VIS 003 — University campus\n"
        )
        self.assertEqual([row["vis"] for row in result["requests"]], ["VIS-001", "VIS-002", "VIS-003"])
        self.assertEqual(len(result["requests"]), 3)

    def test_duplicate_vis_is_reported(self):
        result = app.parse_vis("VIS-001: first image\nVIS-001: second image\n")
        self.assertEqual(len(result["requests"]), 1)
        self.assertEqual(result["duplicates"], ["VIS-001"])


class UniquenessTests(unittest.TestCase):
    def test_candidate_identity_ignores_query_parameters(self):
        first = app._candidate_identity("https://images.example/photo.jpg?width=300")
        second = app._candidate_identity("https://images.example/photo.jpg?width=1200")
        self.assertEqual(first, second)

    def test_zip_requires_exactly_one_image_per_vis(self):
        expected = ["VIS-001", "VIS-002"]
        one_item = [app.ZipItem(vis="VIS-001", image_url="https://images.example/a.jpg")]
        issues = app._validate_zip_coverage(expected, one_item)
        self.assertTrue(any(issue["type"] == "missing_vis" for issue in issues))

    def test_zip_rejects_two_images_for_one_vis(self):
        expected = ["VIS-001"]
        items = [
            app.ZipItem(vis="VIS-001", image_url="https://images.example/a.jpg"),
            app.ZipItem(vis="VIS-001", image_url="https://images.example/b.jpg"),
        ]
        issues = app._validate_zip_coverage(expected, items)
        self.assertTrue(any(issue["type"] == "duplicate_vis_selection" for issue in issues))

    def test_zip_requires_original_source_page(self):
        expected = ["VIS-001"]
        items = [app.ZipItem(vis="VIS-001", image_url="https://images.example/a.jpg")]
        issues = app._validate_zip_coverage(expected, items)
        self.assertTrue(any(issue["type"] == "missing_source_page" for issue in issues))

    def test_recommendations_are_allocated_uniquely(self):
        requests = [
            {"vis": "VIS-001", "request": "York street"},
            {"vis": "VIS-002", "request": "York station"},
        ]
        shared = {
            "identity_key": "shared", "image_url": "https://images.example/shared.jpg", "match_score": 95,
            "title": "York", "provider": "Test",
        }
        second = {
            "identity_key": "second", "image_url": "https://images.example/second.jpg", "match_score": 80,
            "title": "York station", "provider": "Test",
        }
        results = app._allocate_unique_recommendations(
            requests,
            {"VIS-001": [shared, second], "VIS-002": [shared]},
            4,
        )
        recommended = [row["recommended_identity_key"] for row in results]
        self.assertEqual(len(set(recommended)), 2)
        self.assertTrue(all(recommended))


class PerceptualHashTests(unittest.TestCase):
    def _png(self, draw_shape=False):
        image = Image.new("RGB", (128, 96), "white")
        if draw_shape:
            draw = ImageDraw.Draw(image)
            draw.rectangle((20, 20, 100, 75), fill="black")
        output = io.BytesIO()
        image.save(output, format="PNG")
        return output.getvalue()

    def test_identical_image_hashes_match(self):
        first = app.perceptual_hash(self._png(True))
        second = app.perceptual_hash(self._png(True))
        self.assertEqual(first, second)

    def test_different_image_hashes_are_not_identical(self):
        first = app.perceptual_hash(self._png(False))
        second = app.perceptual_hash(self._png(True))
        self.assertNotEqual(first, second)

    def test_resized_reencoded_copy_is_detected_as_same_visual(self):
        original = Image.new("RGB", (128, 96), "white")
        ImageDraw.Draw(original).rectangle((20, 20, 100, 75), fill="black")
        first = io.BytesIO()
        original.save(first, format="PNG")
        second = io.BytesIO()
        original.resize((256, 192)).save(second, format="JPEG", quality=88)
        hash_one = app.perceptual_hash(first.getvalue())
        hash_two = app.perceptual_hash(second.getvalue())
        self.assertLessEqual(app._hash_distance(hash_one, hash_two), app.PHASH_DUPLICATE_THRESHOLD)


class ProviderAdapterTests(unittest.TestCase):
    def test_openverse_adapter_keeps_source_and_direct_image_urls(self):
        payload = {
            "results": [{
                "id": "ov-1",
                "title": "York street photograph",
                "url": "https://images.example/york.jpg",
                "thumbnail": "https://images.example/york-thumb.jpg",
                "foreign_landing_url": "https://source.example/york",
                "creator": "Photographer",
                "license": "by-sa",
                "width": 1600,
                "height": 1200,
            }]
        }
        with patch.object(app, "_provider_json", return_value=payload):
            result = app._openverse_search("York street", 8)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["provider"], "Openverse")
        self.assertEqual(result[0]["source_page"], "https://source.example/york")

    def test_commons_adapter_extracts_license_and_file_page(self):
        payload = {
            "query": {"pages": {"42": {
                "pageid": 42,
                "title": "File:York station.jpg",
                "imageinfo": [{
                    "url": "https://upload.wikimedia.org/york.jpg",
                    "thumburl": "https://images.example/york-thumb.jpg",
                    "descriptionurl": "https://commons.wikimedia.org/wiki/File:York_station.jpg",
                    "mime": "image/jpeg",
                    "width": 1800,
                    "height": 1200,
                    "extmetadata": {
                        "Artist": {"value": "Example photographer"},
                        "LicenseShortName": {"value": "CC BY-SA 4.0"},
                        "LicenseUrl": {"value": "https://creativecommons.org/licenses/by-sa/4.0/"},
                    },
                }],
            }}}
        }
        with patch.object(app, "_provider_json", return_value=payload):
            result = app._commons_search("York station", 8)
        self.assertEqual(len(result), 1)
        self.assertEqual(result[0]["license"], "CC BY-SA 4.0")
        self.assertIn("commons.wikimedia.org/wiki/File", result[0]["source_page"])

    def test_loc_adapter_chooses_largest_image_variant(self):
        payload = {
            "results": [{
                "id": "https://www.loc.gov/item/123/",
                "title": "York historical photograph",
                "image_url": [
                    "https://tile.loc.gov/service/pnp/york_150px.jpg",
                    "https://tile.loc.gov/service/pnp/york_640px.jpg",
                    "https://tile.loc.gov/service/pnp/york_v.jpg",
                ],
                "contributor": "Library of Congress",
                "rights": "Check rights advisory",
            }]
        }
        with patch.object(app, "_provider_json", return_value=payload):
            result = app._loc_search("York", 8)
        self.assertEqual(len(result), 1)
        self.assertTrue(result[0]["image_url"].endswith("york_v.jpg"))
        self.assertEqual(result[0]["provider"], "Library of Congress")

    def test_private_download_destinations_are_rejected(self):
        with self.assertRaises(ValueError):
            app._validate_public_https_url("https://127.0.0.1/private.jpg")


class DownloadRetryTests(unittest.TestCase):
    class FakeResponse:
        def __init__(self, content, status=200, headers=None):
            self.status_code = status
            self.headers = headers or {"Content-Type": "image/png", "Content-Length": str(len(content))}
            self.url = "https://images.example/test.png"
            self.is_redirect = False
            self.is_permanent_redirect = False
            self.ok = 200  600
            self._content = content
            self.closed = False

        def iter_content(self, chunk_size):
            yield self._content

        def close(self):
            self.closed = True

    def _png(self):
        image = Image.new("RGB", (32, 24), "white")
        output = io.BytesIO()
        image.save(output, format="PNG")
        return output.getvalue()

    def test_safe_download_retries_one_transient_network_error(self):
        content = self._png()
        response = self.FakeResponse(content)
        with patch.object(app, "_validate_public_https_url", side_effect=lambda value: value), \
             patch.object(app.requests, "get", side_effect=[requests.ConnectionError("temporary"), response]), \
             patch.object(app.time, "sleep"):
            result = app.safe_download("https://images.example/test.png")
        self.assertEqual(result["content"], content)
        self.assertEqual(result["format"], "PNG")

    def test_safe_download_reports_long_429_retry_after_without_bypassing_limit(self):
        response = self.FakeResponse(b"", status=429, headers={"Retry-After": "60"})
        with patch.object(app, "_validate_public_https_url", side_effect=lambda value: value), \
             patch.object(app.requests, "get", return_value=response):
            with self.assertRaisesRegex(ValueError, "rate-limited"):
                app.safe_download("https://images.example/test.png")
        self.assertTrue(response.closed)


class ZipEndpointTests(unittest.TestCase):
    def setUp(self):
        self.client = TestClient(app.app)

    def _image(self, shape):
        image = Image.new("RGB", (128, 96), "white")
        draw = ImageDraw.Draw(image)
        if shape == "rectangle":
            draw.rectangle((12, 12, 110, 80), fill="black")
        elif shape == "circle":
            draw.ellipse((25, 10, 100, 85), fill="black")
        output = io.BytesIO()
        image.save(output, format="PNG")
        return output.getvalue()

    def _fake_download(self, mapping):
        def fake(url):
            content = mapping[url]
            return {
                "content": content,
                "extension": "png",
                "width": 128,
                "height": 96,
                "format": "PNG",
                "final_url": url,
                "content_type": "image/png",
            }
        return fake

    def test_complete_zip_contains_one_image_per_vis(self):
        first = self._image("rectangle")
        second = self._image("circle")
        mapping = {
            "https://images.example/one.png": first,
            "https://images.example/two.png": second,
        }
        payload = {
            "expected_vis": ["VIS-001", "VIS-002"],
            "items": [
                {"vis": "VIS-001", "image_url": "https://images.example/one.png", "source_page": "https://sources.example/one"},
                {"vis": "VIS-002", "image_url": "https://images.example/two.png", "source_page": "https://sources.example/two"},
            ],
        }
        with patch.object(app, "safe_download", self._fake_download(mapping)):
            response = self.client.post("/download-zip", json=payload)
        self.assertEqual(response.status_code, 200)
        with zipfile.ZipFile(io.BytesIO(response.content)) as archive:
            names = set(archive.namelist())
            self.assertIn("VIS-001.png", names)
            self.assertIn("VIS-002.png", names)
            self.assertIn("manifest.json", names)
            self.assertIn("quality_report.json", names)

    def test_research_job_assigns_unique_recommendations(self):
        shared = {
            "identity_key": "shared",
            "image_url": "https://images.example/shared.jpg",
            "title": "York image",
            "provider": "Test source",
            "match_score": 95,
        }
        alternative = {
            "identity_key": "alternative",
            "image_url": "https://images.example/alternative.jpg",
            "title": "York street",
            "provider": "Test source",
            "match_score": 75,
        }
        def fake_search(query, page_size=12):
            if "station" in query.lower():
                results = [shared]
            else:
                results = [shared, alternative]
            return {"results": results, "providers": {}}
        payload = {
            "requests": [
                {"vis": "VIS-001", "request": "York street"},
                {"vis": "VIS-002", "request": "York station"},
            ],
            "candidates_per_vis": 4,
        }
        with patch.object(app, "_search_all", side_effect=fake_search):
            response = self.client.post("/research-jobs", json=payload)
        self.assertEqual(response.status_code, 200)
        job = self.client.get(f"/research-jobs/{response.json()['job_id']}").json()
        self.assertEqual(job["status"], "completed")
        recommended = [item["recommended_identity_key"] for item in job["results"]]
        self.assertEqual(len(set(recommended)), 2)

    def test_exact_duplicate_blocks_the_whole_zip(self):
        duplicate = self._image("rectangle")
        mapping = {
            "https://images.example/one.png": duplicate,
            "https://images.example/two.png": duplicate,
        }
        payload = {
            "expected_vis": ["VIS-001", "VIS-002"],
            "items": [
                {"vis": "VIS-001", "image_url": "https://images.example/one.png", "source_page": "https://sources.example/one"},
                {"vis": "VIS-002", "image_url": "https://images.example/two.png", "source_page": "https://sources.example/two"},
            ],
        }
        with patch.object(app, "safe_download", self._fake_download(mapping)):
            response = self.client.post("/download-zip", json=payload)
        self.assertEqual(response.status_code, 422)
        self.assertIn("exact_duplicate", [issue["type"] for issue in response.json()["detail"]["issues"]])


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
        self.assertEqual(result["ignored_lines"], 0)
    
    def test_parse_vis_counts_malformed_vis_like_lines(self):
        """Malformed VIS-like lines should increment ignored_lines."""
        text = "VISxyz: Invalid\nVIS-: Missing number\nVIS-001: Valid\n"
        result = app.parse_vis(text)
        self.assertEqual(len(result["requests"]), 1)
        self.assertEqual(result["requests"][0]["vis"], "VIS-001")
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


if __name__ == "__main__":
    unittest.main()
