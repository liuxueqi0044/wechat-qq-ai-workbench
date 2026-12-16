import json
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from provider import _messages, select_character_recall


class LinmianTests(unittest.TestCase):
    def test_profile_and_old_excerpts_are_only_enabled_for_qq_private(self):
        cfg = {
            "qq_private_persona": "linmian",
            "platform": "qq",
            "kind": "private",
            "persona": "原有的人设",
            "relationship": "这是老朋友",
            "character_recall": [[{"role": "user", "content": "这次检索到的原句"}]],
        }
        def payload(overrides):
            return json.dumps(_messages(cfg | overrides, [], "你大学读的哪儿？", 120), ensure_ascii=False)

        active = payload({})
        for term in ("强强、破镜重圆", "电子树洞", "南京师范大学", "百度贴吧", "陌陌", "这是老朋友",
                     "initial_delay_sec", "这次检索到的原句"):
            self.assertIn(term, active)
        for term in ("南京审计大学", "阿栗"):
            self.assertNotIn(term, active)
        for overrides in ({"qq_private_persona": ""}, {"kind": "group"}, {"kind": None},
                          {"platform": "wechat"}):
            with self.subTest(overrides=overrides):
                content = payload(overrides)
                self.assertIn("原有的人设", content)
                self.assertNotIn("南京师范大学", content)
                self.assertNotIn("百度贴吧", content)
                self.assertNotIn("这次检索到的原句", content)

    def test_recall_keeps_question_answer_and_corrections_in_order(self):
        rows = [
            {"role": "user", "content": "我喝奶茶要五分糖", "timestamp": 10},
            {"role": "assistant", "content": "行啊", "timestamp": 11},
            {"role": "user", "content": "我外卖晚到了", "timestamp": 12},
            {"role": "assistant", "content": "等多久了", "timestamp": 13},
            {"role": "user", "content": "以后奶茶给我换无糖", "timestamp": 14},
            {"role": "assistant", "content": "好，下回这样点", "timestamp": 15},
        ]
        excerpts = select_character_recall(rows, "我喝奶茶要什么甜度来着？")
        self.assertEqual(excerpts, [rows[:2], rows[-2:]])
        self.assertEqual(select_character_recall(rows, "图书馆"), [])

    def test_recall_is_bounded_for_repeated_topics(self):
        rows = []
        for day in range(10):
            rows.append({"role": "user", "content": "学校" + "长" * 600, "timestamp": day})
            rows.append({"role": "assistant", "content": "嗯", "timestamp": day})
        excerpts = select_character_recall(rows, "学校叫什么？")
        self.assertEqual([turn[0]["timestamp"] for turn in excerpts], [7, 8, 9])
        self.assertTrue(all(len(row["content"]) <= 400 for turn in excerpts for row in turn))
