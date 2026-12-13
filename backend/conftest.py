import pytest


@pytest.fixture(autouse=True)
def isolate_local_cache(request):
    if not request.config.pluginmanager.hasplugin("django"):
        return

    from django.conf import settings

    if not settings.configured:
        return

    from config.testing import clear_local_test_cache

    clear_local_test_cache()
    request.addfinalizer(clear_local_test_cache)
