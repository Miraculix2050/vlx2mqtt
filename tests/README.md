# Bridge tests

Run from the repository root with Python 3.13. The commands below use a POSIX shell.
On Windows activate the environment with .venv\Scripts\Activate.ps1 in PowerShell.

Python discovery also runs the notification helper. Put Perl on PATH and install
JSON and HTML::Entities first (Debian packages libjson-perl and libhtml-parser-perl).

    python -m venv .venv
    . .venv/bin/activate
    python -m pip install pyvlx==0.2.36 "paho-mqtt>=1.6.1,<3"
    python -m unittest discover -s tests -v

Gateway and MQTT operations are simulated. No live KLF200, broker or LoxBerry is required.
The connection tests cover session ownership, stale replies, pending commands and shutdown.

The startup test imports the bridge and runs PyVLX up to the mocked socket call.
It checks both API settings and the external recovery wait. Upgrade tests run the
shell scripts with temporary directories and service doubles. Use Bash with standard
GNU tools on Linux or Git Bash installed under C:\Program Files\Git on Windows.

For the UI tests install Perl with CGI, Config::Simple and HTML::Template
(on Debian use perl, libcgi-pm-perl, libconfig-simple-perl and libhtml-template-perl).
Run separately from the same directory.

    perl tests/test_frontend.pl
    perl tests/test_notifications_frontend.pl

Notification tests simulate LoxBerry storage and delivery. They send no notifications.
