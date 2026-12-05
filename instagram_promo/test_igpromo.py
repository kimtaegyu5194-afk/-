import datetime as dt
import tempfile
import unittest
from pathlib import Path

import igpromo as ig

CFG = {"handle": "", "post_weekdays": ["화", "목", "토"], "hashtags": ["노래추천", "플레이리스트", "팝송추천"]}


def song(title, date="", artist="keshi", mood="새벽", comment="한 줄 소개", no=1):
    return {"date": date, "title": title, "artist": artist, "mood": mood, "comment": comment, "no": no}


class PlanTest(unittest.TestCase):
    def test_fills_only_empty_dates_on_allowed_weekdays(self):
        rows = [song("a"), song("b", date="2026-12-10"), song("c")]
        ig.plan_dates(rows, dt.date(2026, 12, 6), CFG["post_weekdays"])
        # 12/8 화, 12/10 목은 이미 사용 중이라 건너뛰고 12/12 토
        self.assertEqual([r["date"] for r in rows], ["2026-12-08", "2026-12-10", "2026-12-12"])


class CaptionTest(unittest.TestCase):
    def test_hashtags_are_capped_and_deduplicated(self):
        cap = ig.build_caption(song("right here", artist="노래추천", mood="새 벽"), CFG)
        tags = cap.splitlines()[-1].split()
        self.assertEqual(tags, ["#노래추천", "#플레이리스트", "#팝송추천", "#새벽"])
        many = dict(CFG, hashtags=list("abcdefg"))
        self.assertEqual(len(ig.build_caption(song("x"), many).splitlines()[-1].split()), ig.MAX_HASHTAGS)

    def test_caption_contains_song_line(self):
        self.assertIn("right here — keshi", ig.build_caption(song("right here"), CFG))


class PickDueTest(unittest.TestCase):
    rows = [song("old", "2026-12-08"), song("today", "2026-12-10"), song("future", "2026-12-12")]
    today = dt.date(2026, 12, 10)

    def test_catches_up_oldest_missed_post_first(self):
        self.assertEqual(ig.pick_due(self.rows, self.today, [])["title"], "old")

    def test_skips_songs_already_on_the_account(self):
        posted = [ig.build_caption(self.rows[0], CFG)]
        self.assertEqual(ig.pick_due(self.rows, self.today, posted)["title"], "today")
        posted.append(ig.build_caption(self.rows[1], CFG))
        self.assertIsNone(ig.pick_due(self.rows, self.today, posted))

    def test_ignores_posts_older_than_lookback(self):
        self.assertIsNone(ig.pick_due(self.rows, dt.date(2026, 12, 20), []))


class CardTest(unittest.TestCase):
    def test_cards_have_instagram_sizes(self):
        from PIL import Image

        row = song("아주 긴 제목의 노래 A Very Long Song Title Indeed", "2026-12-10")
        with tempfile.TemporaryDirectory() as tmp:
            for size in (ig.STORY, ig.FEED):
                out = Path(tmp) / f"{size[1]}.jpg"
                ig.render_card(row, CFG, size, out)
                with Image.open(out) as im:
                    self.assertEqual((im.size, im.format), (size, "JPEG"))


if __name__ == "__main__":
    unittest.main()
