"""The conversion of old stores at close: a session that ends converts the profile's stores, once, in the
background, after it has closed its own store. A second session that tries while one converts fails at once (the
store's exclusive lock) and leaves it: the holder converts it when it closes, or the next session does."""
import _hermes_scrub  # noqa: F401  (state.db is read through agent.redact: a stand-in where Hermes is absent)
import _scope_off  # noqa: F401  (the provider uses the default memory in any folder)
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from unittest import mock

os.environ.setdefault("BREADCRUMBS_SUMMARIZE", "0")  # unit tests never start the real model

from breadcrumbs.index import Index
from breadcrumbs.lines import put_text
from breadcrumbs.store import Store
from breadcrumbs_hermes import hermes_ingest
from breadcrumbs_hermes.hermes import BreadcrumbsProvider

CONVERT = "breadcrumbs_hermes.hermes_ingest.convert"  # imported in _convert_old_stores: patched where it is called


def old_store(home):
    """A breadcrumbs folder of a release before 0.6.0: a store with blobs and no "format"."""
    store = Store(os.path.join(home, "store"))
    index = Index(os.path.join(home, "index.db"))
    try:
        put_text(store, b"a copied text\n")  # the old release kept a copy of every text
        store.flush()
    finally:
        index.close()
        store.close()
    os.remove(os.path.join(home, "store", "format"))
    return home


class BackgroundTest(unittest.TestCase):
    """_background runs its target on its own thread and names it."""

    def test_the_target_runs_on_its_own_thread(self):
        seen, done = {}, threading.Event()

        def target():
            seen["thread"] = threading.current_thread().name
            done.set()

        p = BreadcrumbsProvider()
        p._background(target, "breadcrumbs-test-task")
        self.assertTrue(done.wait(5))
        self.assertEqual(seen["thread"], "breadcrumbs-test-task")


class ConvertAtCloseTest(unittest.TestCase):
    """The conversion runs at the close (shutdown), after this instance's own store is closed."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.home = os.path.realpath(self.tmp.name)
        self.base = os.path.join(self.home, "breadcrumbs")
        os.makedirs(self.base)
        self.providers = []
        self.env = mock.patch.dict(os.environ, {"BREADCRUMBS_SCOPE": "off"})  # the profile's default memory
        self.env.start()
        self.addCleanup(self.env.stop)

    def provider(self, session="s1"):
        p = BreadcrumbsProvider()
        p.initialize(session, hermes_home=self.home, platform="gateway", agent_context="primary", cwd=self.home)
        self.providers.append(p)
        return p

    def tearDown(self):
        for p in self.providers:
            p.shutdown()
            if p._convert_thread is not None:
                p._convert_thread.join(30)  # a conversion left running would touch the next test's files

    def scope(self, name="a-project-1234abcd"):
        return old_store(os.path.join(self.base, "scopes", name))

    def test_a_close_with_nothing_old_starts_nothing(self):
        p = self.provider()
        p.shutdown()
        self.assertIsNone(p._convert_thread)

    def test_an_old_store_of_the_profile_is_converted_at_the_close(self):
        home = self.scope()
        p = self.provider()
        self.assertIn(home, p._old_stores())
        p.shutdown()
        p._convert_thread.join(30)
        self.assertEqual(hermes_ingest.old_stores(self.home), [])  # converted
        self.assertIn("converted 1 old store(s)", p._convert_said)

    def test_cli_exit_does_not_abandon_conversion(self):
        home = self.scope()
        subprocess.run([sys.executable, "-c", """
import time
import _hermes_scrub
from breadcrumbs_hermes import hermes_ingest
from breadcrumbs_hermes.hermes import BreadcrumbsProvider
import sys
convert = hermes_ingest.convert
def slow(*args):
    time.sleep(0.25)
    return convert(*args)
hermes_ingest.convert = slow
p = BreadcrumbsProvider()
p.initialize('probe', hermes_home=sys.argv[1], platform='cli', agent_context='primary', cwd=sys.argv[1])
p.shutdown()
""", self.home], check=True, timeout=30,
            env={**os.environ, "PYTHONPATH": os.pathsep.join([os.path.dirname(__file__), *sys.path])})
        self.assertTrue(os.path.isfile(os.path.join(home, "store", "format")))

    def test_the_conversion_runs_after_the_store_of_this_instance_is_closed(self):
        self.scope()
        p = self.provider()
        seen = {}
        real = hermes_ingest.convert

        def recorded(roots, db_path):
            seen["store"] = p.store
            return real(roots, db_path)

        with mock.patch(CONVERT, recorded):
            p.shutdown()
        p._convert_thread.join(30)
        self.assertIsNone(seen["store"])  # shutdown closed the store before the conversion

    def test_a_second_session_that_tries_while_one_converts_fails_and_leaves_it(self):
        home = self.scope()
        # a holder is another PROCESS: flock does not conflict between two opens in one process on macOS
        holder = subprocess.Popen(
            [sys.executable, "-c",
             "import time\nfrom breadcrumbs.store import Store\ns = Store(%r)\nprint('held', flush=True)\ntime.sleep(60)" % os.path.join(home, "store")],
            stdout=subprocess.PIPE, text=True)
        self.addCleanup(holder.wait)
        self.addCleanup(holder.kill)
        self.assertEqual(holder.stdout.readline().strip(), "held")
        p = self.provider()
        p.shutdown()  # tries at once and fails: the holder has the store
        p._convert_thread.join(30)
        self.assertIn("1 store(s)", p._convert_said)  # told, not dropped silently
        self.assertIn("next session", p._convert_said)
        self.assertTrue(hermes_ingest.old_stores(self.home))
        holder.kill()  # the holder goes: the next session converts it
        holder.wait()
        self.assertTrue(hermes_ingest.old_stores(self.home))  # left, not half converted
        self.provider().shutdown()  # ... the next session
        for p in self.providers:
            if p._convert_thread is not None:
                p._convert_thread.join(30)
        self.assertEqual(hermes_ingest.old_stores(self.home), [])

    def test_a_failure_is_logged_and_never_raised(self):
        self.scope()
        p = self.provider()

        def broken(roots, db_path):
            raise OSError("the disk is full")

        with mock.patch(CONVERT, broken):
            p.shutdown()  # no raise
        p._convert_thread.join(30)
        log = open(os.path.join(self.base, "provider.log"), encoding="utf-8").read()
        self.assertIn("the disk is full", log)
        self.assertIn("1 store(s) failed", p._convert_said)  # told too
        self.assertTrue(hermes_ingest.old_stores(self.home))  # left for the next session

    def test_a_subagent_or_cron_instance_does_not_convert(self):
        self.scope()
        p = BreadcrumbsProvider()
        p.initialize("kid", hermes_home=self.home, platform="cli", agent_context="subagent", cwd=self.home)
        self.providers.append(p)
        self.assertEqual(p._old_stores(), [])
        p.shutdown()  # its close
        self.assertIsNone(p._convert_thread)
        self.assertTrue(hermes_ingest.old_stores(self.home))


if __name__ == "__main__":
    unittest.main()
