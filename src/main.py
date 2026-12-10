"""Video Vault - entry point.

Run:  python main.py
It takes no arguments. The passphrase is typed into the app window only;
it is never accepted on the command line (where it would show up in process
lists and shell history).
"""

import sys


def main():
    if len(sys.argv) > 1:
        # Deliberately do not echo the arguments back: one might be a passphrase.
        sys.stderr.write("Video Vault takes no command-line arguments. "
                         "Type the passphrase in the app window.\n")
        return 2
    import app
    app.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
