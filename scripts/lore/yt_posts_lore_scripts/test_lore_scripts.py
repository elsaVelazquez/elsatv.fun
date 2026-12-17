#!/usr/bin/env python3
"""
test_lore_scripts.py — regression tests for the pieces the archive depends on.

    venv/bin/python scripts/lore/yt_posts_lore_scripts/test_lore_scripts.py

No pytest, no fixtures, no network, no tesseract, no images on disk: every test
below is a pure function or a fake transport, so the whole file runs in under a
second and can be run anywhere. What it locks is behaviour that was either
documented in the scripts' own docstrings or proved by the refactor against a
1742-record baseline:

  - the OCR noise filter and de-duplication (ocr_engine)
  - the JSON/env helpers never raising on bad input (lore_io)
  - the three spending brakes, and the ledger not inflating on re-runs
  - the page's escaping, CDN rewriting and fallback URLs
"""
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))

import build_posts_html as page                                    # noqa: E402
import lore_io                                                     # noqa: E402
import ocr_engine                                                  # noqa: E402
import ocr_llm_openai as llm                                       # noqa: E402


class CleanText(unittest.TestCase):
    def test_drops_blank_lines_and_keeps_inner_breaks(self):
        self.assertEqual(ocr_engine.clean_text('a\n\n  \nb\n'), 'a\nb')

    def test_strips_indent_tesseract_adds(self):
        self.assertEqual(ocr_engine.clean_text('   hello   '), 'hello')


class Plausibility(unittest.TestCase):
    """The filter that separates language from tesseract's guesses at texture."""

    def test_keeps_readable_sentences(self):
        for line in ('Show me your boobs', "I'm not interested",
                     'Community posts on YouTube'):
            self.assertTrue(ocr_engine.plausible(line), line)

    def test_drops_noise_and_speckle(self):
        for line in ('RFs', 'Ay hy', '2 Se SH', '~~ || ~~', '@@ 12 @@'):
            self.assertFalse(ocr_engine.plausible(line), line)

    def test_digits_alone_are_never_language(self):
        self.assertFalse(ocr_engine.plausible('3:25'))
        self.assertFalse(ocr_engine.plausible('75K'))


class Dedupe(unittest.TestCase):
    def test_skips_lines_already_in_the_first_pass(self):
        d = ocr_engine.LineDeduper('Show me your boobs')
        self.assertEqual(d('Show me your boobs'), [])

    def test_matches_through_punctuation_and_case(self):
        d = ocr_engine.LineDeduper('Show me your boobs!')
        self.assertEqual(d('show   me your   BOOBS'), [])

    def test_keeps_new_lines_and_remembers_them_across_readings(self):
        d = ocr_engine.LineDeduper('')
        first = d('Community posts archive')
        second = d('Community posts archive')
        self.assertEqual(first, ['Community posts archive'])
        self.assertEqual(
            second, [], 'a later reading must not repeat a kept line')

    def test_drops_fragments_shorter_than_four_significant_characters(self):
        self.assertEqual(ocr_engine.LineDeduper('')('-- >> ...'), [])


class JsonHelpers(unittest.TestCase):
    def setUp(self):
        self.dir = Path(tempfile.mkdtemp())

    def test_missing_file_returns_default_without_raising(self):
        self.assertIsNone(lore_io.read_json(self.dir / 'nope.json'))
        self.assertEqual(lore_io.read_json(self.dir / 'nope.json', {}), {})

    def test_corrupt_file_returns_default_and_warns_once(self):
        bad = self.dir / 'bad.json'
        bad.write_text('{not json')
        out = io.StringIO()
        with redirect_stdout(out):
            self.assertEqual(lore_io.read_json(bad, {'x': 1}), {'x': 1})
        self.assertIn('unreadable', out.getvalue())

    def test_read_json_images_normalises_every_bad_shape(self):
        good = self.dir / 'good.json'
        good.write_text(json.dumps({'images': {'a.jpg': {'text': 'hi'}}}))
        self.assertEqual(lore_io.read_json_images(
            good), {'a.jpg': {'text': 'hi'}})
        self.assertEqual(lore_io.read_json_images(self.dir / 'nope.json'), {})
        wrong = self.dir / 'wrong.json'
        wrong.write_text(json.dumps({'images': 'not a mapping'}))
        self.assertEqual(lore_io.read_json_images(wrong), {})

    def test_atomic_write_leaves_no_tmp_and_creates_parents(self):
        target = self.dir / 'deep' / 'out.json'
        lore_io.write_json_atomic(target, {'a': 1})
        self.assertEqual(json.loads(target.read_text()), {'a': 1})
        self.assertEqual(list(target.parent.glob('*.tmp')), [])

    def test_env_value_prefers_environment_then_dotenv(self):
        env_file = self.dir / '.env'
        env_file.write_text('MY_KEY="from-file"\nOTHER=1\n')
        self.assertEqual(lore_io.env_value(
            'MY_KEY', env_file=env_file), 'from-file')
        self.assertEqual(lore_io.env_value('OTHER', env_file=env_file), '1')
        self.assertEqual(lore_io.env_value('ABSENT', env_file=env_file), '')


class Pricing(unittest.TestCase):
    def test_price_uses_the_models_own_rate(self):
        # 1M in + 1M out at gpt-4o-mini rates = 0.15 + 0.60
        self.assertAlmostEqual(llm.price_of(1_000_000, 1_000_000, 'gpt-4o-mini'),
                               0.75)

    def test_worst_case_exceeds_the_typical_estimate(self):
        self.assertGreater(llm.worst_case('gpt-4o-mini'),
                           llm.estimate('gpt-4o-mini'))


class CostPolicy(unittest.TestCase):
    """The brakes. Each is checked before a request, never after."""

    def test_uncapped_always_may_spend(self):
        self.assertTrue(llm.CostPolicy().may_spend(10_000))

    def test_count_brakes_take_the_strictest(self):
        policy = llm.CostPolicy(limit=5, max_images=3)
        self.assertEqual(len(policy.how_many(list('abcdefgh'))), 3)

    def test_ceiling_stops_before_the_request_that_would_cross_it(self):
        policy = llm.CostPolicy(max_cost=0.01, model='gpt-4o-mini')
        worst = llm.worst_case('gpt-4o-mini')
        self.assertTrue(policy.may_spend(0.01 - worst))
        self.assertFalse(policy.may_spend(0.01 - worst / 2))

    def test_capped_reports_whether_any_brake_was_given(self):
        self.assertFalse(llm.CostPolicy().capped)
        self.assertTrue(llm.CostPolicy(limit=1).capped)
        self.assertTrue(llm.CostPolicy(max_cost=0.01).capped)


class FakeTransport:
    def __init__(self, content='hello world', fail_after=None):
        self.content = content
        self.calls = 0
        self.fail_after = fail_after

    def transcribe(self, data_uri, model, key):
        if self.fail_after is not None and self.calls >= self.fail_after:
            self.calls += 1
            raise RuntimeError('HTTP 500: boom')
        self.calls += 1
        return {'usage': {'prompt_tokens': 1200, 'completion_tokens': 50},
                'choices': [{'message': {'content': self.content}}]}


class ReplyParsing(unittest.TestCase):
    def test_no_text_sentinel_becomes_empty_and_not_ok(self):
        reading = llm.parse_reply(
            {'usage': {'prompt_tokens': 1, 'completion_tokens': 1},
             'choices': [{'message': {'content': 'NO TEXT'}}]}, 'gpt-4o-mini')
        self.assertEqual((reading.text, reading.ok), ('', False))

    def test_missing_choices_is_not_an_exception(self):
        reading = llm.parse_reply({'usage': {}, 'choices': []}, 'gpt-4o-mini')
        self.assertFalse(reading.ok)

    def test_real_text_is_ok_and_billed(self):
        reading = llm.parse_reply(
            {'usage': {'prompt_tokens': 1000, 'completion_tokens': 0},
             'choices': [{'message': {'content': ' hi '}}]}, 'gpt-4o-mini')
        self.assertEqual((reading.text, reading.ok), ('hi', True))
        self.assertGreater(reading.usd, 0)


class Ledger(unittest.TestCase):
    """Every run() below writes llm_text.json, so OUT is redirected in setUp.

    It was not, once: a test called run() with done={} while llm.OUT still
    pointed at the real lore/YTelsaTVposts/llm_text.json, and the test suite
    emptied 290 paid-for vision readings. Tests never touch the archive now.
    """

    def setUp(self):
        self._saved_out = llm.OUT
        llm.OUT = Path(tempfile.mkdtemp()) / 'llm_text.json'
        self._saved_images = llm.IMAGES
        self._saved_ledger = llm.LEDGER
        llm.IMAGES = Path(tempfile.mkdtemp())
        llm.LEDGER = Path(tempfile.mkdtemp()) / 'llm_spend.json'
        from PIL import Image
        Image.new('RGB', (8, 8), (30, 30, 30)).save(llm.IMAGES / 'a.jpg')

    def tearDown(self):
        llm.OUT = self._saved_out
        llm.IMAGES = self._saved_images
        llm.LEDGER = self._saved_ledger

    def test_accumulates_across_runs_and_keeps_total_in_step(self):
        path = Path(tempfile.mkdtemp()) / 'spend.json'
        ledger = llm.Ledger(path)
        ledger.add('gpt-4o-mini', 0.10)
        ledger.add('gpt-4o-mini', 0.05)
        history = json.loads(path.read_text())
        self.assertAlmostEqual(history['gpt-4o-mini'], 0.15)
        self.assertAlmostEqual(history['total'], 0.15)

    def test_the_ledger_counts_each_request_once_across_a_long_run(self):
        """The bug: save() every 20 images also re-added everything spent so far."""
        from PIL import Image
        images = Path(tempfile.mkdtemp())
        Image.new('RGB', (8, 8), (30, 30, 30)).save(images / 'a.jpg')
        out = Path(tempfile.mkdtemp()) / 'llm_text.json'
        path = Path(tempfile.mkdtemp()) / 'spend.json'
        saved_out, saved_images = llm.OUT, llm.IMAGES
        llm.OUT, llm.IMAGES = out, images
        try:
            stats = llm.run(['a.jpg'] * 45, {}, model='gpt-4o-mini', key='x',
                            policy=llm.CostPolicy(model='gpt-4o-mini'),
                            transport=FakeTransport(), ledger=llm.Ledger(path),
                            sleep=lambda s: None)
        finally:
            llm.OUT, llm.IMAGES = saved_out, saved_images
        self.assertAlmostEqual(json.loads(path.read_text())['total'],
                               stats.spent, places=5)

    def test_save_never_shrinks_the_archive(self):
        """The guard that would have made the emptied llm_text.json impossible."""
        llm.OUT.write_text(json.dumps({'images': {'a.jpg': {'text': 'kept'},
                                                  'b.jpg': {'text': 'kept'}}}))
        llm.save({'c.jpg': {'text': 'new', 'chars': 3}}, 'gpt-4o-mini')
        images = json.loads(llm.OUT.read_text())['images']
        self.assertEqual(sorted(images), ['a.jpg', 'b.jpg', 'c.jpg'])

    def test_chars_of_tolerates_a_record_that_is_just_a_string(self):
        """A hand-repaired llm_text.json had string values; this crashed a run."""
        self.assertEqual(llm.chars_of({'a.jpg': 'four',
                                       'b.jpg': {'chars': 5}}), 9)

    def test_a_no_op_run_does_not_inflate_the_total(self):
        """The bug the refactor fixed: the ledger was rebuilt from saved records."""
        path = Path(tempfile.mkdtemp()) / 'spend.json'
        ledger = llm.Ledger(path)
        done = {}
        todo = ['a.jpg']
        llm.run(todo, done, model='gpt-4o-mini', key='x',
                policy=llm.CostPolicy(model='gpt-4o-mini'),
                transport=FakeTransport(), ledger=ledger, sleep=lambda s: None)
        self.assertTrue(path.exists(), 'a run that spent money must write the ledger')
        after_first = json.loads(path.read_text())['total']
        llm.run([], dict(done), model='gpt-4o-mini', key='x',
                policy=llm.CostPolicy(model='gpt-4o-mini'),
                transport=FakeTransport(), ledger=ledger, sleep=lambda s: None)
        self.assertAlmostEqual(json.loads(path.read_text())[
                               'total'], after_first)


class RunLoop(unittest.TestCase):
    def setUp(self):
        self.out = Path(tempfile.mkdtemp()) / 'llm_text.json'
        self._saved = llm.OUT
        llm.OUT = self.out
        self._images = llm.IMAGES
        llm.IMAGES = Path(tempfile.mkdtemp())
        # A real (tiny) JPEG: read_one opens and re-encodes every image before
        # the transport is ever called, so a placeholder file would not do.
        from PIL import Image
        Image.new('RGB', (8, 8), (30, 30, 30)).save(llm.IMAGES / 'a.jpg')

    def tearDown(self):
        llm.OUT, llm.IMAGES = self._saved, self._images

    def run_it(self, todo, policy, transport, ledger=None):
        return llm.run(todo, {}, model='gpt-4o-mini', key='x', policy=policy,
                       transport=transport,
                       ledger=ledger or llm.Ledger(
                           Path(tempfile.mkdtemp()) / 'l.json'),
                       sleep=lambda s: None)

    def test_ceiling_stops_the_loop_early_and_keeps_what_it_paid_for(self):
        stats = self.run_it(['a.jpg'] * 200,
                            llm.CostPolicy(max_cost=0.01, model='gpt-4o-mini'),
                            FakeTransport())
        self.assertIn('cost ceiling', stats.stopped_early)
        self.assertLess(stats.spent, 0.01 + llm.worst_case('gpt-4o-mini'))
        self.assertTrue(self.out.exists())

    def test_failure_streak_gives_up_instead_of_looping_forever(self):
        stats = self.run_it(['a.jpg'] * 20,
                            llm.CostPolicy(model='gpt-4o-mini'),
                            FakeTransport(fail_after=0))
        self.assertIn('failures in a row', stats.stopped_early)
        self.assertEqual(stats.processed, 0)

    def test_count_brake_bounds_the_run(self):
        """main() trims the queue with policy.how_many() before run() sees it."""
        policy = llm.CostPolicy(limit=3)
        stats = self.run_it(
            policy.how_many(['a.jpg'] * 50), policy, FakeTransport())
        self.assertEqual(stats.processed, 3)


class PageRendering(unittest.TestCase):
    def test_escape_keeps_line_breaks_and_escapes_markup(self):
        self.assertEqual(page.esc('<b>a</b>\nb'), '&lt;b&gt;a&lt;/b&gt;<br>b')

    def test_esc_handles_none(self):
        self.assertEqual(page.esc(None), '')

    def test_cdn_path_swaps_only_the_size_token(self):
        url = 'https://yt3.ggpht.com/abc=w1080-h1080-l90'
        self.assertEqual(page.cdn_path(url), 'https://yt3.ggpht.com/abc=s800')

    def test_cdn_path_ignores_non_ggpht_urls(self):
        self.assertEqual(page.cdn_path('https://example.com/a.jpg'), '')
        self.assertEqual(page.cdn_path(''), '')

    def test_is_absolute(self):
        self.assertTrue(page.is_absolute('https://x/y'))
        self.assertFalse(page.is_absolute('web/a.webp'))
        self.assertFalse(page.is_absolute(''))

    def test_fallback_url_matches_webp_layout_and_respects_empty_host(self):
        host = page.ImageHost(base='https://img.elsatv.fun/', prefix='web')
        self.assertEqual(host.url('abc_1.jpg'),
                         'https://img.elsatv.fun/web/abc_1.webp')
        self.assertEqual(page.NO_HOST.url('abc_1.jpg'), '')

    def test_fallback_url_with_empty_prefix_puts_files_at_the_root(self):
        host = page.ImageHost(base='https://r2.example', prefix='')
        self.assertEqual(host.url('a.jpg'), 'https://r2.example/a.webp')

    def test_image_path_prefers_the_stamped_copy(self):
        self.assertEqual(page.image_path({'stamped': 'datestamped/a.jpg',
                                          'file': 'a.jpg'}),
                         'datestamped/a.jpg')
        self.assertEqual(page.image_path({'file': 'a.jpg'}), 'images/a.jpg')

    def test_render_image_prefers_absolute_cdn_and_emits_fallback(self):
        img = {'file': 'a.jpg', 'cdn': 'https://yt3.ggpht.com/x=s800',
               'llm_text': 'hi'}
        html = page.render_image(img, 0, {'published': 'Nov 1, 2026'},
                                 page.ImageHost(base='https://img.example'))
        self.assertIn('src="https://yt3.ggpht.com/x=s800"', html)
        self.assertIn('data-fallback="https://img.example/web/a.webp"', html)
        self.assertIn('OpenAI · vision', html)
        self.assertIn('<time datetime="">Nov 1, 2026</time>', html)

    def test_render_image_ignores_a_cdn_that_is_not_a_url(self):
        img = {'file': 'a.jpg', 'cdn': 'webp'}
        html = page.render_image(img, 0)
        self.assertIn('src="images/a.jpg"', html)

    def test_readers_are_rendered_in_documented_order(self):
        img = {'file': 'a.jpg', 'llm_text': 'L',
               'ocr_text': 'O', 'ocr_extra': 'E'}
        html = page.render_image(img, 0)
        self.assertLess(html.index('OpenAI · vision'), html.index('pass 1'))
        self.assertLess(html.index('pass 1'), html.index('multi-pass'))

    def test_render_comments_marks_replies_and_empty_state(self):
        self.assertIn('none', page.render_comments([]))
        html = page.render_comments([
            {'author': 'a', 'text': 't', 'is_reply': True, 'likes': '2'}])
        self.assertIn('class="reply"', html)
        self.assertIn('♥ 2', html)

    def test_jump_links_offer_the_oldest_only_when_there_is_one_beyond_the_cut(self):
        days = {f'2026-11-{d:02d}': {'display': str(d)}
                for d in range(1, page.JUMP_COUNT + 2)}
        html = page.render_jump({'days': days})
        self.assertIn('>oldest</a>', html)
        short = dict(list(days.items())[:2])
        self.assertNotIn('oldest</a>', page.render_jump({'days': short}))

    def test_anchor_id_is_the_homepage_contract(self):
        self.assertEqual(page.anchor_id('2026-11-12'), 'd-2026-11-12')

    def test_attach_cdn_urls_joins_the_parallel_lists(self):
        payload = {'days': {'k': {'posts': [{'images': [
            {'file': 'a.jpg'}, {'file': 'b.jpg'}]}]}}}
        page.attach_cdn_urls(payload, {'a.jpg': 'https://yt3.ggpht.com/a=w1'})
        imgs = payload['days']['k']['posts'][0]['images']
        self.assertEqual(imgs[0]['cdn'], 'https://yt3.ggpht.com/a=s800')
        self.assertEqual(imgs[1]['cdn'], '')


class Queue(unittest.TestCase):
    """The queue must shrink. This is the bug that re-paid for the archive daily."""

    def setUp(self):
        import backfill_quality as bq
        import sync_posts
        self.sync, self.bq = sync_posts, bq
        self.patches = []      # (object, attribute, original value)

    def tearDown(self):
        for obj, attr, old in self.patches:
            setattr(obj, attr, old)

    def set(self, obj, attr, value):
        self.patches.append((obj, attr, getattr(obj, attr)))
        setattr(obj, attr, value)

    def test_a_tesseract_reading_does_not_put_an_image_in_the_vision_queue(self):
        """The exact bug: 230 'already read' of 400 queued, every single day."""
        files = ['a.jpg', 'b.jpg', 'c.jpg']
        self.set(self.sync, 'archive_images', lambda: files)
        self.set(self.sync, 'load', lambda path, default=None: {
            'ocr.json': {'images': {f: {'text': 'real words here that read fine'}
                                    for f in files}},
            'ocr_extra.json': {'images': {f: {'ocr_extra': 'more real words'}
                                          for f in files}},
            'llm_text.json': {'images': {'a.jpg': {'text': 'vision text'}}},
        }.get(Path(path).name, default or {}))
        gaps = self.sync.unread_images()
        self.assertEqual(gaps['pass 1'], [])
        self.assertEqual(gaps['multi-pass'], [])
        # ALL THREE are read well by tesseract, so none of them needs the paid
        # vision model — a good tesseract reading settles an image.
        self.assertEqual(gaps['vision'], [])

    def test_only_an_image_with_no_usable_reading_goes_to_the_vision_queue(self):
        """The vision model is the fallback for tesseract's noise, nothing else."""
        files = ['a.jpg', 'b.jpg', 'c.jpg']
        self.set(self.sync, 'archive_images', lambda: files)
        self.set(self.sync, 'load', lambda path, default=None: {
            'ocr.json': {'images': {
                'a.jpg': {'text': 'real words here that read fine'},
                'b.jpg': {'text': 'RFs Ay hy 2 Se SH'},      # noise -> needs vision
                'c.jpg': {'text': ''},                        # nothing -> needs vision
            }},
            'ocr_extra.json': {'images': {f: {'ocr_extra': ''} for f in files}},
            'llm_text.json': {'images': {'a.jpg': {'text': 'vision text'}}},
        }.get(Path(path).name, default or {}))
        gaps = self.sync.unread_images()
        self.assertEqual(gaps['vision'], ['b.jpg', 'c.jpg'])  # only the two unread ones

    def test_quality_settles_noise_only_when_a_vision_reading_exists(self):
        used = ['a.jpg', 'b.jpg', 'c.jpg']
        ocr = {'a.jpg': {'text': 'RFs Ay hy 2 Se SH'},      # noise, vision exists
               'b.jpg': {'text': 'RFs Ay hy 2 Se SH'},      # noise, no vision
               'c.jpg': {'text': 'a real sentence about posts'}}
        llm = {'a.jpg': {'text': 'a real sentence from vision'}}
        status, superseded = self.bq.classify(used, ocr, {}, llm)
        self.assertEqual(status, {'a.jpg': 'noise', 'b.jpg': 'none', 'c.jpg': 'ok'})
        self.assertEqual(superseded, {'a.jpg': ['pass 1']})

    def test_quality_never_crashes_on_a_record_that_is_not_a_mapping(self):
        """One odd shape on disk was stopping the whole sync at step 7."""
        status, _ = self.bq.classify(['a.jpg'], {'a.jpg': 'not a record'},
                                     {}, {'a.jpg': {'text': 'real vision text'}})
        self.assertEqual(status, {'a.jpg': 'noise'})

    def test_vision_runs_newest_post_first(self):
        """The archive grows at the top, so the queue is walked backwards."""
        import inspect
        src = inspect.getsource(llm.main)
        self.assertIn('reversed(todo)', src)


if __name__ == '__main__':
    unittest.main(verbosity=2)
