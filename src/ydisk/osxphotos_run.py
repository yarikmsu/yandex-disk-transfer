"""The osxphotos command line, with photoscript's recovery from timed-out calls turned off.

When an AppleScript call to Photos times out, photoscript runs `killall Photos` and relaunches
Photos from AppleScript, polling it at once. The relaunched Photos gets stuck before it loads
its library, so one slow moment in Photos stopped whole runs. Without the recovery a timed-out
call fails only its own chunk, and photos_cmd checks that Photos answers before the next one.
"""

import sys


def main() -> int:
    import osxphotos.__main__  # slow to import; this module only runs as its own process
    from photoscript.script_loader import configure_run_script

    configure_run_script(retry_enabled=False)
    return osxphotos.__main__.cli_main()


if __name__ == "__main__":
    sys.exit(main())
