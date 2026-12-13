from unittest import TextTestResult

from django.core.cache import caches
from django.core.cache.backends.locmem import LocMemCache
from django.test.runner import DiscoverRunner, ParallelTestSuite, RemoteTestResult, RemoteTestRunner


def clear_local_test_cache():
    """Match cache lifetime to database isolation without touching external caches."""
    cache = caches["default"]
    if isinstance(cache, LocMemCache):
        cache.clear()


class _CacheIsolation:
    def startTest(self, test):
        clear_local_test_cache()
        super().startTest(test)

    def stopTest(self, test):
        try:
            super().stopTest(test)
        finally:
            clear_local_test_cache()


class _RemoteCacheResult(_CacheIsolation, RemoteTestResult):
    pass


class _RemoteCacheRunner(RemoteTestRunner):
    resultclass = _RemoteCacheResult


class _ParallelCacheSuite(ParallelTestSuite):
    runner_class = _RemoteCacheRunner


class CacheIsolatedTestRunner(DiscoverRunner):
    parallel_test_suite = _ParallelCacheSuite

    def get_resultclass(self):
        resultclass = super().get_resultclass() or TextTestResult

        class CacheIsolatedResult(_CacheIsolation, resultclass):
            pass

        return CacheIsolatedResult
