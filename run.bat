@echo off
REM Zenalyst Mini MIS Dashboard - one command wrapper.
REM   run.bat --input <folder> --output <folder> [--rules <rules.md>]
python "%~dp0run.py" run %*
