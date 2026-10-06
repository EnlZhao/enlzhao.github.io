import io
import importlib.util
import tarfile
import unittest


SPEC = importlib.util.spec_from_file_location("refresh_pubs", ".github/scripts/refresh_pubs.py")
refresh = importlib.util.module_from_spec(SPEC)
assert SPEC.loader is not None
SPEC.loader.exec_module(refresh)


class RefreshPubsTests(unittest.TestCase):
    def test_extracts_arxiv_id_from_scholar_resources(self):
        articles = [{
            "title": "Example paper",
            "year": "2026",
            "resources": [{"link": "https://arxiv.org/pdf/2607.26998v2"}],
        }]
        normalized = refresh.normalize_serpapi_articles(articles)
        self.assertEqual(normalized[0]["arxiv_id"], "2607.26998")

    def test_extracts_arxiv_id_from_scholar_publication(self):
        articles = [{
            "title": "Example paper",
            "year": "2025",
            "publication": "arXiv preprint arXiv:2511.14467, 2025",
        }]
        normalized = refresh.normalize_serpapi_articles(articles)
        self.assertEqual(normalized[0]["arxiv_id"], "2511.14467")

    def test_prefers_first_referenced_framework_pdf(self):
        files = {
            "paper.tex": b"\\includegraphics{system.pdf}\\includegraphics{results.pdf}",
            "system.pdf": b"system",
            "results.pdf": b"results",
        }
        selected = refresh.select_framework_pdf(files)
        self.assertEqual(selected[0], "system.pdf")

    def test_rejects_unsafe_archive_members(self):
        self.assertIsNone(refresh._safe_archive_name("../../outside.pdf"))
        self.assertIsNone(refresh._safe_archive_name("/absolute.pdf"))
        self.assertEqual(refresh._safe_archive_name("fig/system.pdf"), "fig/system.pdf")

    def test_reads_tar_source_files(self):
        buffer = io.BytesIO()
        with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
            info = tarfile.TarInfo("paper.tex")
            content = b"\\includegraphics{arch.pdf}"
            info.size = len(content)
            archive.addfile(info, io.BytesIO(content))
        original_get = refresh.http_get

        class Response:
            status_code = 200
            content = buffer.getvalue()

        refresh.http_get = lambda *args, **kwargs: Response()
        try:
            files = refresh.read_arxiv_source_files("1234.56789")
            self.assertEqual(files["paper.tex"], b"\\includegraphics{arch.pdf}")
        finally:
            refresh.http_get = original_get

    def test_cleans_formal_venue(self):
        self.assertEqual(
            refresh.clean_venue("Proceedings of the 2026 IEEE Symposium on Security and Privacy, 2026"),
            "IEEE Symposium on Security and Privacy",
        )
        self.assertIsNone(refresh.clean_venue("arXiv preprint arXiv:2607.26998"))

    def test_parses_publication_bibtex(self):
        entries = refresh.parse_pubs_bib(
            "@misc{demo, author={A Author}, title={A Paper}, year={2026}}"
        )
        self.assertEqual(entries[0]["ID"], "demo")
        self.assertEqual(entries[0]["title"], "A Paper")


if __name__ == "__main__":
    unittest.main()
