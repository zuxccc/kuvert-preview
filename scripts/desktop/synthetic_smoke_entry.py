"""Process-local test isolation for Desktop. Import only from synthetic entrypoints."""
import keyring
from keyring.backends.fail import Keyring


def isolate():
    # An explicit fail backend prevents even OS keyring discovery in this process.
    keyring.set_keyring(Keyring())


def main():
    isolate()
    from backend.desktop import main as serve

    serve()


if __name__ == "__main__":
    main()
