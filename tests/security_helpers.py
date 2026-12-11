"""Shared API authentication material for local tests only."""

TEST_API_KEY = "Test_API_Key_0123456789_abcdefghijklmnopqrstuvwxyz"
TEST_API_KEYS = (
    f"test-client={TEST_API_KEY};"
    "second-client=Second_Test_Key_0123456789_abcdefghijklmnopqrstuvwxyz;"
    "legacy=Legacy_Test_Key_0123456789_abcdefghijklmnopqrstuvwxyz"
)
LEGACY_API_KEY = "Legacy_Test_Key_0123456789_abcdefghijklmnopqrstuvwxyz"
AUTH_HEADERS = {"X-API-Key": TEST_API_KEY}
