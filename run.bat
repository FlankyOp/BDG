@echo off
REM Launch model API server and dashboard (read-only by default)
cd bdg_predictor
start /B python model_api_server.py
start /B python start_frontend.py --no-open
timeout /t 2 /nobreak >nul
start "" "http://127.0.0.1:8000/dashboard.html"
cd ..
