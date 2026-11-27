@echo off
rem Durable Agent Runtime - Windows launcher
rem NOTE: keep this file ASCII-only. cmd.exe parses .bat with the local code page;
rem non-ASCII bytes (UTF-8 Chinese) get split and break the script.
rem usage: run.bat [test|crash|security|bench|trace|demo]
setlocal
cd /d "%~dp0"

if not "%~1"=="" goto dispatch
goto menu

:dispatch
if /i "%~1"=="test"     goto test
if /i "%~1"=="crash"    goto crash
if /i "%~1"=="security" goto security
if /i "%~1"=="bench"    goto bench
if /i "%~1"=="trace"    goto trace
if /i "%~1"=="demo"     goto demo
echo Unknown argument: %~1
goto menu

:menu
echo ============================================
echo   Durable Agent Runtime
echo ============================================
echo   1. run tests        (58 cases)
echo   2. crash recovery   (kill -9 -^> reclaim -^> take over)
echo   3. security demo    (20 red-team + sandbox + approval)
echo   4. benchmark        (50 cases, 6 metrics)
echo   5. open trace html  (browser)
echo   6. plain demo
echo   0. exit
echo ============================================
set /p choice=Enter a number: 
if "%choice%"=="1" goto test
if "%choice%"=="2" goto crash
if "%choice%"=="3" goto security
if "%choice%"=="4" goto bench
if "%choice%"=="5" goto trace
if "%choice%"=="6" goto demo
goto end

:test
python -m unittest discover -s tests -t . -v
goto done

:crash
python -m ar.cli crash
goto done

:security
python -m ar.cli security
goto done

:bench
python -m ar.bench
goto done

:demo
python -m ar.cli demo -n 2
goto done

:trace
if exist "bench\out\trace-sample.html" (
    start "" "bench\out\trace-sample.html"
) else (
    echo No trace file yet. Run "run.bat bench" first.
)
goto end

:done
echo.
echo ---- done. press any key ----
pause >nul
:end
endlocal