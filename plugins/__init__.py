"""Local NoneBot plugins.

The package-level ``load_tests`` hook keeps ``unittest`` discovery from
importing production plugins as if they were test modules. Real tests live in
the top-level ``tests`` package and initialize NoneBot with isolated settings.
"""


def load_tests(loader: object, tests: object, pattern: str | None) -> object:
    return tests
