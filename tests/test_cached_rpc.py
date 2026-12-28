"""The Desktop poll is a profile-scoped cache read, not a refresh."""
import importlib.util
import json
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


class CachedQuotaTests(unittest.TestCase):
    def test_cached_rpc(self):
        root = Path(__file__).resolve().parents[1]
        spec = importlib.util.spec_from_file_location("quota_rpc_test", root / "__init__.py")
        assert spec is not None and spec.loader is not None
        plugin = importlib.util.module_from_spec(spec)
        with tempfile.TemporaryDirectory() as directory, patch.dict(sys.modules, {
            spec.name: plugin,
            "hermes_constants": SimpleNamespace(get_hermes_home=lambda: Path(directory)),
        }):
            spec.loader.exec_module(plugin)
            ctx = SimpleNamespace(register_command=Mock(), register_cli_command=Mock())
            plugin.register(ctx)  # older Hermes without register_rpc
            ctx.register_cli_command.assert_called_once()
            methods = {}
            ctx.register_rpc = methods.__setitem__
            plugin.register(ctx)
            self.assertIn("cached", methods)
            read = methods["cached"]
            with patch.object(plugin.commands, "refresh_quota_cache") as refresh:
                self.assertIsNone(read({}, session_id=None)["age_s"])
                providers = {"demo": {"windows": []}}
                (Path(directory) / "quota_cache.json").write_text(
                    json.dumps({"providers": providers, "timezone": "UTC"}), encoding="utf-8")
                data = read({"profile": "default"}, session_id=None)
                self.assertEqual(data["providers"], providers)
                self.assertEqual(data, json.loads(plugin.commands._render_quota_json()))
                with self.assertRaises(ValueError):
                    read({"refresh": True}, session_id=None)
                refresh.assert_not_called()
