import contextlib
import io
import json
import os
import secrets
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path
from unittest.mock import patch

import mkv_curator as app


def synthetic_credentials():
    return {name: secrets.token_hex(16) for name in ("tmdb_token", "tvdb_key", "tvdb_pin")}


class NamingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.cfg = self.root / "config.toml"
        self.credentials = synthetic_credentials()
        self.cfg.write_text("[providers]\n" + "".join(f'{k}="{v}"\n' for k, v in self.credentials.items()))
        self.eff = json.loads(self.cli("--print-effective-config", "--rename"))

    def cli(self, *args, exitcode=0):
        argv = ["app", "--input", str(self.root), "--config", str(self.cfg),
                "--ffprobe-bin", sys.executable, "--ffmpeg-bin", sys.executable, *args]
        with patch.object(sys, "argv", argv), patch.object(app.signal, "signal"), \
                contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(out):
            rc = app.main()
            self.assertEqual(rc, exitcode, out.getvalue())
            for value in self.credentials.values():
                self.assertNotIn(value, out.getvalue())
            return out.getvalue()

    def test_release_template_has_only_empty_provider_settings(self):
        template = Path(__file__).resolve().parents[1] / "config.example.toml"
        providers = tomllib.loads(template.read_text())["providers"]
        self.assertEqual(set(providers), set(self.credentials))
        self.assertTrue(all(value == "" for value in providers.values()))

    def test_examples(self):
        for src, expected in {
            "Seven.Stories.in.The.City.S06E04.MULTi.1080p.WEB.H264.mkv": "Seven Stories in The City S06E04",
            "XYZ.2026.S01E08.VOSTFR.1080p.WEB-DL.mkv": "XYZ 2026 S01E08",
            "10.10.10.S01E01.FRENCH.mkv": "10.10.10 S01E01",
            "Seven Stories in The City/Saison 6/S06E04.mkv": "Seven Stories in The City S06E04",
            "Show.S02E02E03.1080p.mkv": "Show S02E02E03",
            "Show.1x02.mkv": "Show S01E02",
            "Blue.Fox.2026.MULTi.1080p.WEB-DL.mkv": "Blue Fox (2026)",
            "L’Art.à.la.plage.2026.FRENCH.1080p.mkv": "L’Art à la plage (2026)",
            "Dune.Part.Two.2024.1080p.mkv": "Dune Part Two (2024)",
        }.items():
            with self.subTest(src=src):
                self.assertEqual(app.clean_stem(app.identify(Path(src)), {}), expected)
        self.assertFalse(app.identify(Path("2026.1080p.DV.mkv")))

    @staticmethod
    def probe(_, src):
        return {"streams": [{"codec_type": "video", "index": 0, "codec_name": "hevc",
                             "width": 3840 if "UHD" in src.name else 1920}]}

    def batch(self, files, previous=None):
        with patch.object(app, "ffprobe_json", side_effect=self.probe):
            return app.prepare_batch(files, self.root, None, self.eff, previous or {}, app.Catalog({}))

    def test_resolution_pairs_and_collision(self):
        low = self.root / "The.Silent.Voyage.2026.1080p.mkv"
        high = self.root / "The.Silent.Voyage.2026.UHD.2160p.mkv"
        self.assertEqual(self.batch([low])[0]["dst"].name, "The Silent Voyage (2026).m4v")
        nested = self.batch([low, self.root / "other release" / high.name])
        self.assertEqual(nested[0]["dst"].name, "The Silent Voyage (2026) 1080p.m4v")
        self.assertEqual(nested[1]["dst"].parent.name, "other release")
        jobs = self.batch([low, high])
        self.assertEqual([j["dst"].name for j in jobs],
                         ["The Silent Voyage (2026) 1080p.m4v", "The Silent Voyage (2026) 4k.m4v"])
        jobs[1]["dst"].touch()
        self.assertEqual(self.batch([low])[0]["dst"], jobs[0]["dst"])
        duplicates = self.batch([low, self.root / "The.Silent.Voyage.2026.MULTi.1080p.mkv"])
        self.assertTrue(all("collision" in j["error"] for j in duplicates))

    def test_resume_uses_localized_path_even_offline(self):
        src = self.root / "Blue.Fox.2026.mkv"
        dst = self.root / "Titre français (2026).m4v"
        dst.touch()
        self.eff.update(resume=True, metadata=True)
        previous = {str(src): {"status": "done", "renamed": True, "dst": str(dst)}}
        with patch.object(app.Catalog, "lookup", side_effect=AssertionError):
            job = self.batch([src], previous)[0]
            self.assertEqual(job["dst"], dst)
            self.assertTrue(app.skip_job(job, self.eff, previous))

    def test_offline_preview_toml_and_cli(self):
        (self.root / "Blue.Fox.2026.MULTi.1080p.mkv").touch()
        before = list(self.root.iterdir())
        with patch.object(app, "ffprobe_json", side_effect=self.probe), patch.object(app, "download") as fetch:
            text = self.cli("--dry-run", "--plain", "--rename", "--metadata")
            self.assertIn("Blue Fox (2026).m4v", text)
            self.assertIn("lookup deferred", text)
            self.cfg.write_text("[behavior]\nrename=true\nmetadata=true\n")
            self.assertIn("DRY-RUN", self.cli("--dry-run"))
            self.assertTrue(json.loads(self.cli("--print-effective-config"))["metadata"])
            fetch.assert_not_called()
        self.assertEqual(list(self.root.iterdir()), before)


class CatalogTests(unittest.TestCase):
    def setUp(self):
        env = patch.dict(os.environ, {"TVDB_API_KEY": "", "TMDB_TOKEN": "", "TVDB_PIN": ""})
        env.start()
        self.addCleanup(env.stop)
        self.movie = app.identify(Path("Blue.Fox.2026.mkv"))
        self.episode = app.identify(Path("XYZ.2026.S01E08.mkv"))
        self.credentials = synthetic_credentials()
        self.catalog = app.Catalog(self.credentials)

    def test_bad_credentials_are_redacted(self):
        def denied(*args, **kwargs):
            raise app.urllib.error.HTTPError("sensitive", 401, "PRIVATE_VALUE", {}, None)
        with patch.object(app, "download", side_effect=denied):
            data, warning = self.catalog.lookup(self.episode)
        self.assertFalse(data)
        self.assertIn("401", warning)
        self.assertNotIn("PRIVATE_VALUE", warning)

    def test_ratings_and_local_audio_labels(self):
        plan = {"audio": {"fra": {"channels": 6}, "eng": {"channels": 8}}}
        opts = {"audio_mode": "stereo_plus_multichannel", "metadata": True}
        cmd = []
        app.append_audio_metadata_args(cmd, plan, opts)
        self.assertEqual([arg for arg in cmd if arg.startswith("handler_name=")], [
            "handler_name=Français · Stéréo", "handler_name=Français · 5.1",
            "handler_name=English · Stereo", "handler_name=English · 7.1"])
        self.assertEqual(app.apple_rating("fr", "12", False), b"fr-movie|-12|300|")
        self.assertEqual(app.apple_rating("us", "TV-PG", True), b"us-tv|TV-PG|400|")
        self.assertIsNone(app.apple_rating("fr", "unknown", True))

    def test_no_credentials_or_ambiguous_match(self):
        with patch.object(app, "download") as fetch:
            self.assertIn("credentials", app.Catalog({}).lookup(self.movie)[1])
            fetch.assert_not_called()
            fetch.return_value = {"results": [{"id": i, "title": "Blue Fox", "release_date": "2026"} for i in (1, 2)]}
            self.assertFalse(self.catalog.lookup(self.movie)[0])
            self.assertFalse(self.catalog.lookup(app.identify(Path("Show.S02E02E03.mkv")))[0])
            self.assertFalse(self.catalog.lookup({})[0])

    def test_movie_translation_credits_and_artwork(self):
        def fake(url, token):
            self.assertEqual(token, self.credentials["tmdb_token"])
            if "search/movie" in url:
                return {"results": [{"id": 14, "original_title": "Blue Fox", "release_date": "2026-03-04"},
                                    {"id": 19, "title": "Blue Fox", "release_date": "1980"}]}
            if "fr-FR" in url:
                return {"title": "Été : le film", "genres": [{"name": "Animation"}],
                        "credits": {"cast": [{"name": "Exemple"}], "crew": [{"job": "Director", "name": "Test"}]},
                        "images": {"posters": [{"iso_639_1": s, "file_path": "/" + s + ".jpg"} for s in ("en", "fr")]},
                        "release_dates": {"results": [{"iso_3166_1": "FR", "release_dates": [{"certification": "12"}]}]}}
            return {"title": "Blue Fox", "overview": "English fallback", "release_date": "2026-03-04"}
        with patch.object(app, "download", side_effect=fake):
            data, warning = self.catalog.lookup(self.movie)
        self.assertIsNone(warning)
        self.assertEqual(app.clean_stem(self.movie, data), "Été le film (2026)")
        self.assertEqual(data["overview"], "English fallback")
        self.assertEqual(data["directors"], ["Test"])
        self.assertTrue(data["poster"].endswith("/fr.jpg"))
        self.assertEqual(data["rating"], ("fr", "12"))

    def test_tvdb_identity_translation_and_series_cache(self):
        session = secrets.token_hex(16)
        def fake(url, token=None, body=None):
            if url.endswith("/login"):
                self.assertEqual(body, {"apikey": self.credentials["tvdb_key"], "pin": self.credentials["tvdb_pin"]})
                return {"data": {"token": session}}
            self.assertEqual(token, session)
            def translations(name):
                return {"nameTranslations": [{"language": "fra", "name": name}],
                        "overviewTranslations": [{"language": "eng", "overview": "Synopsis"}]}
            if "search?" in url:
                return {"data": [{"tvdb_id": "17", "name": "XYZ", "year": "2026"}]}
            if "series/17/extended" in url:
                return {"data": {"translations": translations("Agence"), "originalNetwork": {"name": "Network"}}}
            if "episodes/official" in url:
                return {"data": {"episodes": [{"id": 7, "seasonNumber": 1, "number": 7},
                                              {"id": 8, "seasonNumber": 1, "number": 8}]}}
            self.assertIn("episodes/8/extended", url)
            return {"data": {"id": 8, "seriesId": 17, "translations": translations("La suite")}}
        with patch.object(app, "download", side_effect=fake) as fetch:
            data, warning = self.catalog.lookup(self.episode)
            self.assertIsNone(warning)
            self.assertEqual(data["title"], "La suite")
            self.assertEqual(app.clean_stem(self.episode, data), "Agence 2026 S01E08")
            self.assertEqual(data["overview"], "Synopsis")
            self.catalog.lookup(self.episode)
            self.assertEqual(sum("series/17/extended" in c.args[0] for c in fetch.call_args_list), 1)
            self.assertEqual(sum("/login" in c.args[0] for c in fetch.call_args_list), 1)

    def test_episode_fallback_and_mismatch(self):
        def fake(url, *args, **kwargs):
            if "thetvdb" in url:
                raise TimeoutError("do not log credentials")
            if "search/tv" in url:
                return {"results": [{"id": 3, "name": "XYZ", "first_air_date": "2026-03-04"}]}
            if "/episode/8" in url:
                return {"name": "Episode", "season_number": 1, "episode_number": 8}
            return {"name": "XYZ"}
        with patch.object(app, "download", side_effect=fake):
            self.assertEqual(self.catalog.lookup(self.episode)[0]["provider"], "TMDB")
            self.episode["episodes"] = [9]
            self.assertFalse(self.catalog.lookup(self.episode)[0])

    def test_reject_unsafe_images(self):
        with patch.object(app, "download") as fetch:
            with self.assertRaises(ValueError):
                app.poster_bytes("https://example.org/poster.jpg")
            fetch.assert_not_called()
            fetch.return_value = b"not an image"
            with self.assertRaises(ValueError):
                app.poster_bytes("https://image.tmdb.org/fake.jpg")
