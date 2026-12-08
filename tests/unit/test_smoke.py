import bot


def test_package_imports() -> None:
    assert bot.__name__ == "bot"
