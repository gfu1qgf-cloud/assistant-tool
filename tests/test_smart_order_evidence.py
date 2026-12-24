"""Order uncertainty stays local; filename numbers cannot invent script matches."""
from pathlib import Path
from random import Random
import tempfile
import unittest

from app_plugins.builtin.smart_video_editor import engine
from test_smart_video_editor import _DictionaryWhisperModel


class LocalOrderEvidenceTests(unittest.TestCase):
    def test_window_scores_match_word_pair_alignment_with_reused_token_masks(self):
        rng = Random(1682)
        vocabulary = ["dôvera", "dovera", "dôvere", "vidíme", "vidime", "charlie", "charli",
                      "je", "že", "词", "العالم", "عالم"]
        for _ in range(45):
            expected = rng.choices(vocabulary, k=rng.randrange(1, 65))
            source = rng.choices(vocabulary, k=70)
            match_masks = {}
            for observed in (source[:40], source[15:60], source[25:]):
                matched = len(engine._token_lcs_pairs(expected, observed))
                precision, recall = matched / len(observed), matched / len(expected)
                word_score = 2 * precision * recall / (precision + recall) if matched else 0.0
                compact = engine._edit_similarity("".join(expected), "".join(observed))
                reference = max(word_score, word_score * 0.72 + compact * 0.28)
                self.assertEqual(engine._sequence_score(expected, observed, match_masks=match_masks), reference)

    def test_compact_similarity_matches_levenshtein_for_long_unicode_text(self):
        def reference(left, right):
            if not left or not right:
                return 0.0
            row = list(range(len(right) + 1))
            for i, first in enumerate(left, 1):
                next_row = [i]
                for j, second in enumerate(right, 1):
                    next_row.append(min(row[j] + 1, next_row[j - 1] + 1, row[j - 1] + (first != second)))
                row = next_row
            return 1.0 - row[-1] / max(len(left), len(right))

        examples = [("", ""), ("", "text"), ("abc", "zabc!"), ("کتاب", "کتاب‌ها"),
                    ("dôvera" * 80, "dovera" * 65 + "😀"), ("词句" * 75, "词段" * 90)]
        rng = Random(1680)
        for _ in range(180):
            examples.append(tuple("".join(rng.choices("aébآ词😀 ", k=rng.randrange(60))) for _ in range(2)))
        for left, right in examples:
            self.assertEqual(engine._edit_similarity(left, right), reference(left, right))
            self.assertEqual(engine._edit_similarity(right, left), reference(left, right))

    def test_script_range_refresh_preserves_proven_tail_with_unanchored_text(self):
        lines, words = engine.build_script_word_records("alpha bravo omega")
        settings = engine.normalize_smart_video_editor_settings({"tail_padding_ms": 250})
        spoken = [
            {"text": "alpha", "start": 0.2, "end": 0.8},
            {"text": "bravo", "start": 1.1, "end": 2.0},
            {"text": "ending", "start": 3.0, "end": 3.96},
        ]
        for voice_gaps, expected_end in (([[4.312, 10.027]], 4.562), ([], 10.027)):
            with self.subTest(voice_evidence=bool(voice_gaps)):
                clip = {"original_duration": 10.027, "script_word_start": 0, "script_word_end": 2,
                        "words": spoken, "breath_gap_ranges": [[4.312, 10.027]],
                        "voice_absence_ranges": voice_gaps}
                engine._refresh_clip_after_script_range(clip, words, lines, settings)
                self.assertFalse(clip["word_timeline"][-1]["anchor"])
                self.assertAlmostEqual(clip["trim_end"], expected_end, places=3)
                self.assertEqual(any(item["kind"] == "tail_cut" for item in clip["boundary_decisions"]),
                                 bool(voice_gaps))

    def analyze(self, texts, script):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        sources = []
        mapping = {}
        for index, text in enumerate(texts, 1):
            source = root / f"[{index:02}] speech.mp4"
            source.write_bytes(f"synthetic-{index}".encode())
            sources.append(str(source))
            mapping[source.name] = text
        return engine.analyze_smart_video_jobs([{
            "task_id": "order-test", "task_dir": str(root), "script": script,
            "language": "en", "sources": sources,
        }], _DictionaryWhisperModel(mapping), {
            "silence_detection_enabled": False, "voice_detection_enabled": False,
        })

    def test_unmatched_numbered_tail_does_not_turn_verified_clips_red(self):
        spoken = ["alpha bravo charlie delta", "echo foxtrot golf hotel", "india juliet kilo lima"]
        unrelated = ["cats sleep under moonlight", "rivers flow towards oceans"]
        result = self.analyze(spoken + unrelated, "\n".join(spoken))
        task = result["tasks"][0]
        self.assertEqual(task["ordering_mode"], "filename_fallback")
        for clip in task["clips"][:3]:
            self.assertTrue(clip["content_order_reliable"])
            self.assertNotEqual(clip["status"], "pink")
            self.assertFalse(any(issue["kind"] == "filename_order_fallback" for issue in clip["issues"]))
        for clip in task["clips"][3:]:
            self.assertEqual(clip["script_word_start"], -1)
            self.assertEqual(clip["expected_text"], "")
            self.assertEqual(clip["status"], "pink")
            self.assertTrue(any(issue["kind"] == "script_position_unmatched" for issue in clip["issues"]))
            self.assertFalse(any(issue["kind"] == "authoritative_script_range_inferred" for issue in clip["issues"]))
        blockers = engine.smart_video_export_blockers(result)
        self.assertEqual([item["clip_index"] for item in blockers], [3, 4])
        for clip in task["clips"][3:]:
            clip["included"] = False
        self.assertEqual(engine.smart_video_export_blockers(result), [])
        self.assertEqual(" ".join(clip["expected_text"] for clip in task["clips"][:3]), " ".join(spoken))

    def test_unmatched_middle_is_not_assigned_a_word_between_good_neighbors(self):
        script = "alpha bravo charlie delta\necho foxtrot golf hotel"
        result = self.analyze(["alpha bravo charlie delta", "cats sleep under moonlight", "echo foxtrot golf hotel"], script)
        clips = result["tasks"][0]["clips"]
        self.assertEqual(clips[1]["script_word_start"], -1)
        self.assertEqual(clips[1]["expected_text"], "")
        self.assertEqual((clips[0]["script_word_start"], clips[0]["script_word_end"]), (0, 3))
        self.assertEqual((clips[2]["script_word_start"], clips[2]["script_word_end"]), (4, 7))

    def test_repeated_line_uses_neighbors_and_replacement_take_fills_its_own_slot(self):
        opening = "amber forest meadow sunrise"
        repeated = "everyone pause before reading the letter"
        first_reading = "librarian " + repeated
        bridge = "garden lantern willow ivy"
        replacement = "packet arrives tomorrow with wax seals"
        closing = "goodbye readers leave through west gate"
        result = self.analyze(
            [opening, first_reading, bridge, repeated, closing, replacement, replacement],
            "\n".join([opening, first_reading, bridge, repeated, replacement, closing]),
        )
        task = result["tasks"][0]
        included = [clip for clip in task["clips"] if clip["included"]]
        self.assertEqual([clip["source_index"] for clip in included], [0, 1, 2, 3, 5, 4])
        self.assertTrue(included[3]["content_order_reliable"])
        self.assertEqual(included[3]["expected_text"], repeated)
        self.assertEqual(included[4]["expected_text"], replacement)
        self.assertEqual(task["missing_blocks"], [])
        self.assertEqual(engine.smart_video_export_blockers(result), [])
        warned = [
            clip["source_index"] for clip in included
            if any(issue["kind"] == "filename_content_order_conflict" for issue in clip["issues"])
        ]
        self.assertEqual(warned, [5, 4])

    def test_repeated_line_without_two_neighboring_matches_stays_uncertain(self):
        evidence = [
            {"start": 1, "end": 7, "reliable": True},
            {"start": 1, "end": 7, "reliable": False, "score": 1.0},
            {"start": 8, "end": 12, "reliable": True},
        ]
        assignments = [None, {"start": 13, "end": 19, "adjusted_score": 1.0}, None]
        self.assertEqual(engine._resolve_repeated_order_evidence(evidence, assignments), evidence)

    def test_longer_take_can_fill_tail_of_higher_scoring_shorter_take(self):
        head = "amber forest meadow sunrise everyone pause before reading the letter garden lantern willow ivy people walk west daily"
        tail = "packet arrives tomorrow"
        following = "fresh snow covers hills"
        result = self.analyze([head, following, f"{head} {tail}"], "\n".join((head, tail, following)))
        task = result["tasks"][0]
        clips = task["clips"]
        included = [clip for clip in clips if clip["included"]]
        self.assertEqual([clip["source_index"] for clip in included], [2, 1])
        self.assertEqual(task["duplicate_count"], 1)
        self.assertEqual(engine.smart_video_export_blockers(result), [])
        longer = next(index for index, clip in enumerate(clips) if clip["source_index"] == 2)
        shorter = next(index for index, clip in enumerate(clips) if clip["source_index"] == 0)
        engine.select_duplicate_group_clip(task, shorter)
        self.assertEqual(clips[shorter]["export_order"], 1)
        self.assertEqual(clips[shorter]["script_word_end"], len(head.split()) - 1)
        self.assertTrue(engine.smart_video_export_blockers(result))
        engine.select_duplicate_group_clip(task, longer)
        self.assertEqual(engine.smart_video_export_blockers(result), [])

    def test_manual_replacement_uses_original_slot_and_does_not_approve_wrong_speech(self):
        script = "alpha bravo charlie delta\necho foxtrot golf hotel"
        result = self.analyze(["alpha bravo charlie delta", "echo foxtrot golf hotel", "cats sleep under moonlight"], script)
        task = result["tasks"][0]
        engine.replace_clip_for_review(task, 0, 2)
        clips = task["clips"]
        self.assertFalse(clips[0]["included"])
        self.assertTrue(clips[2]["included"])
        self.assertEqual(clips[2]["export_order"], 1)
        self.assertTrue(clips[2]["manual_replacement_group"])
        self.assertTrue(engine.smart_video_export_blockers(result))
        engine.select_duplicate_group_clip(task, 0)
        self.assertTrue(clips[0]["included"])
        self.assertFalse(clips[2]["included"])
        self.assertEqual(clips[0]["export_order"], 1)
        self.assertEqual(engine.smart_video_export_blockers(result), [])

    def test_overlap_warning_is_limited_to_involved_clips(self):
        evidence = [{"reliable": True, "start": 0, "end": 9},
                    {"reliable": True, "start": 1, "end": 10},
                    {"reliable": True, "start": 20, "end": 30},
                    {"reliable": False, "start": -1, "end": -1}]
        self.assertEqual(engine._content_order_review_indexes(evidence), {0, 1, 3})
        self.assertFalse(engine._content_order_is_complete(evidence))
        self.assertTrue(engine._content_order_is_complete([evidence[0], evidence[2]]))

    def test_warning_does_not_promote_uncertainty_to_severe_or_hide_real_error(self):
        clips = [{"status": "green"}, {"status": "pink", "issue_reason": "speech mismatch"}]
        engine._add_order_warning(clips, "语音顺序证据不足", "review this position", "filename_order_fallback")
        self.assertEqual(clips[0]["status"], "orange")
        self.assertEqual(clips[1]["status"], "pink")
        self.assertEqual(clips[1]["issue_reason"], "speech mismatch")
        self.assertTrue(all(clip["issues"][0]["severity"] == "orange" for clip in clips))

    def test_nested_overlaps_mark_all_involved_clips_without_marking_clear_tail(self):
        evidence = [{"reliable": True, "start": 0, "end": 100},
                    {"reliable": True, "start": 5, "end": 10},
                    {"reliable": True, "start": 50, "end": 60},
                    {"reliable": True, "start": 110, "end": 120}]
        self.assertEqual(engine._content_order_review_indexes(evidence), {0, 1, 2})

    def test_confident_filename_content_conflict_still_requires_review(self):
        clips = [{"status": "green"}, {"status": "orange"}]
        engine._add_order_warning(clips, "编号与语音顺序冲突", "conflicting order", "filename_content_order_conflict")
        self.assertTrue(all(clip["status"] == "pink" for clip in clips))
