@echo off
chcp 65001 >nul
cd /d "%~dp0"
.venv\Scripts\python.exe -X utf8 _tmp_ocr_test.py > _tmp_ocr_out.txt 2>&1
echo EXITCODE=%errorlevel% >> _tmp_ocr_out.txt
type _tmp_ocr_out.txt
