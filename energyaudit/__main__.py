# WHERE THIS FITS: this is the front door used by `python -m energyaudit ...`. Python runs this file when
# you name the package on the command line (like the 'staff entrance' of the restaurant).
# WHAT GOES IN, WHAT COMES OUT: the words you typed after the package name go in (via cli.py); the
# program's exit code comes out (0 = success, anything else = a problem), which `sys.exit` hands back to
# the terminal.
import sys

from .cli import main

# main() reads the command line, runs the chosen sub-command and returns an exit code.
sys.exit(main())
