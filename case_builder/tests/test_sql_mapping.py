import json
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import Mock

from case_builder.facts.store import VerifiedFactStore
from case_builder.knowledge.sql_mapping import discover_dictionary_mappings


class DictionaryDiscoveryTest(unittest.TestCase):
    fields = {"dict_code": "family", "item_value": "number", "item_label": "caption"}

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.facts_file = self.root / VerifiedFactStore.DEFAULT_REL_PATH
        self.vue = self.root / "Order.vue"
        self.vue.write_text("<template><div>{{ ORDER }}</div></template>", encoding="utf-8")
        self.sql = self.root / "seed.sql"
        self.sql.write_text(
            "CREATE TABLE choices (family VARCHAR(32), number INT, caption VARCHAR(32), password VARCHAR(32));"
            "INSERT INTO choices VALUES ('ORDER', 0, 'Pending', 'hidden'),('ORDER', 1, 'It''s done', 'hidden'),"
            "('ORDER', 2, 'Archived', 'hidden'),('ORDER', 3, 'Unknown', 'hidden');"
            "INSERT INTO users(name) VALUES ('unrelated');",
            encoding="utf-8",
        )
        self.model = Mock()
        self.model.generate_structured_json.return_value = {"metadata_mapping": {"choices": self.fields}}

    def test_cold_sample_offline_replay_and_sql_only_fingerprint(self):
        cold = discover_dictionary_mappings(self.root, self.model)
        self.assertEqual(cold.status, "verified")
        self.assertEqual(cold.model_calls, 1)
        verified = cold.catalog.get("ORDER")
        self.assertEqual(verified.source, "VERIFIED_SQL")
        self.assertEqual([i.label for i in verified.items], ["Pending", "It's done", "Archived", "Unknown"])

        payload = json.loads(self.model.generate_structured_json.call_args.kwargs["user_prompt"])
        samples = payload["tables"]
        self.assertEqual(list(samples), ["choices"])
        self.assertNotIn("password", samples["choices"]["columns"])
        self.assertNotIn("hidden", self.facts_file.read_text(encoding="utf-8"))

        # Warm hit & offline replay
        self.assertTrue(discover_dictionary_mappings(self.root, self.model).cache_hit)
        offline = discover_dictionary_mappings(self.root)
        self.assertTrue(offline.cache_hit)
        self.assertEqual(offline.model_calls, 0)
        self.assertEqual(offline.accepted, cold.accepted)

        # Editing non-SQL source files must NOT invalidate SQL dict cache
        self.vue.write_text("<template><div>{{ ORDER }} updated</div></template>", encoding="utf-8")
        self.assertTrue(discover_dictionary_mappings(self.root).cache_hit)

        # Editing SQL DOES invalidate cache
        self.sql.write_text(
            self.sql.read_text(encoding="utf-8") + "INSERT INTO choices VALUES ('ORDER', 4, 'Closed', 'hidden');",
            encoding="utf-8",
        )
        self.assertEqual(discover_dictionary_mappings(self.root).status, "needs_model")
        self.assertFalse(discover_dictionary_mappings(self.root, self.model).cache_hit)
        self.assertEqual(self.model.generate_structured_json.call_count, 2)

    def test_master_detail_fk_schema_and_soft_delete_filter(self):
        self.sql.write_text(
            "INSERT INTO sys_dict (id, dict_code, dict_name) VALUES ('d1', 'DOC_STATUS', '文档状态');"
            "INSERT INTO sys_dict_item (dict_id, item_value, item_name, del_flag) VALUES "
            "('d1', '1', '生效', '0'), ('d1', '2', '已废弃', '1');",
            encoding="utf-8",
        )
        self.vue.write_text("<template><div>DOC_STATUS</div></template>", encoding="utf-8")
        self.model.generate_structured_json.return_value = {
            "metadata_mapping": {
                "sys_dict_item": {
                    "dict_code": "dict_id",
                    "item_value": "item_value",
                    "item_label": "item_name",
                    "dict_name": "dict_name",
                    "parent_table": "sys_dict",
                    "parent_key": "id",
                    "parent_code": "dict_code",
                }
            }
        }
        res = discover_dictionary_mappings(self.root, self.model)
        self.assertEqual(res.status, "verified")
        ds = res.catalog.get("DOC_STATUS")
        self.assertIsNotNone(ds)
        self.assertEqual(ds.dict_name, "文档状态")
        self.assertEqual([(i.value, i.label) for i in ds.items], [("1", "生效")])

    def test_primary_key_cardinality_guard_and_swapped_value_label_guard(self):
        # 1. RuoYi-style primary-key impersonation: dict_code=1,2,3,4
        self.sql.write_text(
            "INSERT INTO sys_dict_data (dict_code, dict_type, dict_value, dict_label) VALUES "
            "(1, 'sys_user_sex', '0', '男'), (2, 'sys_user_sex', '1', '女'), "
            "(3, 'sys_show_hide', '0', '显示'), (4, 'sys_show_hide', '1', '隐藏');",
            encoding="utf-8",
        )
        self.model.generate_structured_json.return_value = {
            "metadata_mapping": {
                "sys_dict_data": {"dict_code": "dict_code", "item_value": "dict_value", "item_label": "dict_label"}
            }
        }
        pk_res = discover_dictionary_mappings(self.root, self.model)
        self.assertEqual(pk_res.status, "unconfirmed")
        self.assertIn("主键列", pk_res.rejected["sys_dict_data"])

        # 2. Swapped item_value & item_label (Chinese label in item_value, numeric code in item_label)
        self.model.generate_structured_json.return_value = {
            "metadata_mapping": {
                "sys_dict_data": {"dict_code": "dict_type", "item_value": "dict_label", "item_label": "dict_value"}
            }
        }
        swapped_res = discover_dictionary_mappings(self.root, self.model)
        self.assertEqual(swapped_res.status, "unconfirmed")
        self.assertIn("倒置", swapped_res.rejected["sys_dict_data"])
        self.assertFalse(self.facts_file.exists())

    def test_tampered_cache_is_reverified_and_rejected(self):
        self.assertEqual(discover_dictionary_mappings(self.root, self.model).status, "verified")
        data = json.loads(self.facts_file.read_text(encoding="utf-8"))
        data["facts"]["sql_dict:global"]["payload"]["metadata_mapping"]["choices"] = {
            "dict_code": "family", "item_value": "caption", "item_label": "number"
        }
        self.facts_file.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
        self.assertFalse(discover_dictionary_mappings(self.root).accepted)

    def test_conflicting_values_dynamic_columns_and_unsupported_updates_fail_closed(self):
        original = self.sql.read_text(encoding="utf-8")
        for extra in (
            "INSERT INTO choices VALUES ('ORDER', 0, 'Changed', 'private');",
            "INSERT INTO choices VALUES ('ORDER', 4, CONCAT('not','literal'), 'private');",
            "UPDATE choices SET caption='Changed' WHERE number=1;",
        ):
            with self.subTest(extra=extra):
                self.sql.write_text(original + extra, encoding="utf-8")
                result = discover_dictionary_mappings(self.root, self.model)
                self.assertEqual(result.status, "unconfirmed")
                self.assertIn("choices", result.rejected)
                self.assertFalse(self.facts_file.exists())

    def test_provider_failure_is_retryable_and_concurrent_single_flight(self):
        self.model.generate_structured_json.side_effect = RuntimeError("temporary failure")
        self.assertEqual(discover_dictionary_mappings(self.root, self.model).status, "error")
        self.assertFalse(self.facts_file.exists())
        self.model.generate_structured_json.side_effect = None
        with ThreadPoolExecutor(max_workers=3) as workers:
            results = list(workers.map(lambda _: discover_dictionary_mappings(self.root, self.model), range(3)))
        self.assertTrue(all(r.status == "verified" for r in results))
        self.assertEqual(sum(r.model_calls for r in results), 1)
        self.assertEqual(sum(r.cache_hit for r in results), 2)

    def test_sql_parser_decoupled_from_dict_providers(self):
        import inspect
        from case_builder.knowledge import sql_mapping, sql_parser

        self.assertNotIn("dict_providers", inspect.getsource(sql_mapping))
        schemas = {}
        sql_parser.collect_create_table_schemas(
            "CREATE TABLE t_demo (id INT, code VARCHAR(32), PRIMARY KEY (id));",
            schemas,
        )
        self.assertEqual(schemas["t_demo"], ["id", "code"])
        stmts = sql_parser.iter_sql_statements("INSERT INTO t_demo VALUES (1, 'a;b'); -- tail")
        self.assertEqual(len(stmts), 1)
        tuples = sql_parser.extract_sql_value_tuples("(1, 'a;b'), (2, CONCAT('x', 'y'))")
        self.assertEqual(len(tuples), 2)
        self.assertEqual(sql_parser.split_sql_values(tuples[0]), ["1", "a;b"])

    def test_non_standard_menu_and_role_sql_discovery_and_offline_replay(self):
        self.sql.write_text(
            "CREATE TABLE portal_nav (nav_pk VARCHAR(16), nav_pid VARCHAR(16), nav_caption VARCHAR(64), nav_uri VARCHAR(64));"
            "INSERT INTO portal_nav VALUES ('n1', '0', '运营中心', '#'), ('n2', 'n1', '工单管理', '/ops/ticket');"
            "CREATE TABLE portal_grp (grp_pk VARCHAR(16), grp_title VARCHAR(64));"
            "INSERT INTO portal_grp VALUES ('g1', '值班工程师');"
            "CREATE TABLE portal_grp_nav (grp_fk VARCHAR(16), nav_fk VARCHAR(16));"
            "INSERT INTO portal_grp_nav VALUES ('g1', 'n2');",
            encoding="utf-8",
        )
        self.model.generate_structured_json.return_value = {
            "metadata_mapping": {},
            "menu_tables": {
                "portal_nav": {"menu_id": "nav_pk", "parent_id": "nav_pid", "menu_name": "nav_caption", "url": "nav_uri"}
            },
            "role_tables": {
                "portal_grp": {"role_id": "grp_pk", "role_name": "grp_title"}
            },
            "role_menu_tables": {
                "portal_grp_nav": {"role_id": "grp_fk", "menu_id": "nav_fk"}
            },
        }
        res = discover_dictionary_mappings(self.root, self.model)
        self.assertEqual(res.status, "verified")
        self.assertEqual(res.catalog.resolve_menu_breadcrumb("/ops/ticket"), "运营中心 > 工单管理")
        self.assertEqual(res.catalog.resolve_roles_for_entry("/ops/ticket"), ["值班工程师"])

        offline = discover_dictionary_mappings(self.root)
        self.assertTrue(offline.cache_hit)
        self.assertEqual(offline.model_calls, 0)
        self.assertEqual(offline.catalog.resolve_roles_for_entry("/ops/ticket"), ["值班工程师"])
