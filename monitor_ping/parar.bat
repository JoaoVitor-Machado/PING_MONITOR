@echo off
rem Para o Monitor de Ping (mesmo efeito do botao "Encerrar monitor" do painel).
rem Se mudou a porta no config.ini, troque 8765 abaixo.
powershell -NoProfile -Command "try { Invoke-RestMethod -Method Post http://localhost:8765/api/encerrar | Out-Null; 'Monitor encerrado.' } catch { 'Monitor nao estava rodando.' }"
pause
