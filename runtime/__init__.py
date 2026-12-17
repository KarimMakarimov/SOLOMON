"""SOLOMON Runtime Manager (roadmap 4.2, TD-14).

Starts and stops the local stack in a fixed order and stops cleanly, with a
diagnostic, when any step fails:

1. configuration   settings load and validate; required files exist
2. resources       free disk (stop below 2 GiB), RAM and VRAM (warning only)
3. ports           the model and API ports are free
4. PostgreSQL      login with backend/.env through the backend's venv
5. llama-server    started, ``/health`` waited for
6. model identity  ``/props`` reports the configured model file
7. FastAPI         started, ``/health`` (API and database) waited for
8. desktop app     started; closing it shuts everything down

Shutdown runs in reverse order (SIGTERM to each process group, SIGKILL after
10 s). Standard library only: the desktop entry runs ``launcher.py`` with
``/usr/bin/python3``, outside the backend's virtual environment.
"""
