"""The fake `hera-gateway` child of fake_gateway_child.py, which can also stop reading its stdin for
a while (NATIVE-2, tests/test_native_bugs.py). Everything else is the fake child's, unchanged.

Script key, besides those of fake_gateway_child.py:

    stop_reading    {"after": type, "seconds": s}: once the first frame of that type is answered,
                    read nothing for s seconds, then go on as before. A frame written meanwhile
                    stays in the pipe, and one longer than the pipe buffer blocks its writer.
"""
import os
import sys
import time

from fake_gateway_child import FakeChild


class StallingChild(FakeChild):
    stalled = False

    def answer(self, kind, message, body):
        super().answer(kind, message, body)
        rule = self.script.get("stop_reading")
        if rule and rule["after"] == kind and not self.stalled:
            self.stalled = True
            time.sleep(rule["seconds"])


if __name__ == "__main__":
    sys.exit(StallingChild(os.environ.get("FAKE_GATEWAY_SCRIPT") or sys.argv[1]).run())
