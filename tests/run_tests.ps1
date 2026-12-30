# Build and run the host unit tests (protocol encoder/reassembler + queue, and the input decoder).
# Needs any C99 compiler on PATH: gcc, clang, or `zig cc`. No ESP-IDF needed.
$ErrorActionPreference = "Stop"
$root = Split-Path -Parent $PSScriptRoot
$exe  = Join-Path ([System.IO.Path]::GetTempPath()) "wmr_test_protocol.exe"

$cc = $null
foreach ($name in "gcc", "clang", "cc") {
    if (Get-Command $name -ErrorAction SilentlyContinue) { $cc = @($name); break }
}
if (-not $cc -and (Get-Command zig -ErrorAction SilentlyContinue)) { $cc = @("zig", "cc") }
if (-not $cc) { throw "No C compiler found (install gcc/clang/zig, or see README)." }

$sources = "$root\tests\test_protocol.c", "$root\src\wmr_protocol.c", "$root\src\wmr_queue.c", "$root\src\wmr_decoded.c", "$root\src\wmr_decode.c", "$root\src\wmr_controller_driver.c", "$root\src\wmr_psvr2.c", "$root\src\wmr_switch.c"
& $cc[0] $cc[1..($cc.Length)] -std=c99 -Wall -Wextra -Wconversion "-I$root\src" $sources -o $exe
if ($LASTEXITCODE -ne 0) { throw "compile failed" }
& $exe "$root\samples\controller_frames.txt"
$protocolStatus = $LASTEXITCODE

$exeDecode = Join-Path ([System.IO.Path]::GetTempPath()) "wmr_test_decode.exe"
$decodeSources = "$root\tests\test_decode.c", "$root\src\wmr_decode.c", "$root\src\wmr_decoded.c", "$root\src\wmr_controller_driver.c", "$root\src\wmr_psvr2.c", "$root\src\wmr_switch.c"
& $cc[0] $cc[1..($cc.Length)] -std=c99 -Wall -Wextra -Wconversion "-I$root\src" $decodeSources -lm -o $exeDecode
if ($LASTEXITCODE -ne 0) { throw "compile failed (decode)" }
& $exeDecode "$root\samples\controller_frames.txt"
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$exeSwitch = Join-Path ([System.IO.Path]::GetTempPath()) "wmr_test_switch.exe"
$switchSources = "$root\tests\test_switch.c", "$root\src\wmr_psvr2.c", "$root\src\wmr_switch.c", "$root\src\wmr_decoded.c", "$root\src\wmr_decode.c", "$root\src\wmr_controller_driver.c", "$root\src\wmr_discovery.c"
& $cc[0] $cc[1..($cc.Length)] -std=c99 -Wall -Wextra -Wconversion "-I$root\src" $switchSources -lm -o $exeSwitch
if ($LASTEXITCODE -ne 0) { throw "compile failed (switch)" }
& $exeSwitch
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$exePsvr2 = Join-Path ([System.IO.Path]::GetTempPath()) "wmr_test_psvr2.exe"
& $cc[0] $cc[1..($cc.Length)] -std=c99 -Wall -Wextra -Wconversion "-I$root\src" "$root\tests\test_psvr2.c" "$root\src\wmr_psvr2.c" "$root\src\wmr_decoded.c" "$root\src\wmr_decode.c" "$root\src\wmr_controller_driver.c" "$root\src\wmr_switch.c" -lm -o $exePsvr2
if ($LASTEXITCODE -ne 0) { throw "compile failed (psvr2)" }
& $exePsvr2
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$exeLink = Join-Path ([System.IO.Path]::GetTempPath()) "wmr_test_link.exe"
& $cc[0] $cc[1..($cc.Length)] -std=c99 -Wall -Wextra -Wconversion "-I$root\src" "$root\tests\test_link.c" "$root\src\wmr_link.c" -o $exeLink
if ($LASTEXITCODE -ne 0) { throw "compile failed (link)" }
& $exeLink
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$exeStream = Join-Path ([System.IO.Path]::GetTempPath()) "wmr_test_stream_mode.exe"
$streamSources = "$root\tests\test_stream_mode.c", "$root\src\wmr_stream_mode.c", "$root\src\wmr_decoded.c", "$root\src\wmr_decode.c", "$root\src\wmr_controller_driver.c", "$root\src\wmr_psvr2.c", "$root\src\wmr_switch.c"
& $cc[0] $cc[1..($cc.Length)] -std=c99 -Wall -Wextra -Wconversion "-I$root\src" $streamSources -o $exeStream
if ($LASTEXITCODE -ne 0) { throw "compile failed (stream mode)" }
& $exeStream "$root\samples\controller_frames.txt"
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$exeBatch = Join-Path ([System.IO.Path]::GetTempPath()) "wmr_test_batch.exe"
$batchSources = "$root\tests\test_batch.c", "$root\src\wmr_batch.c", "$root\src\wmr_levers.c", "$root\src\wmr_stream_mode.c", "$root\src\wmr_queue.c", "$root\src\wmr_decoded.c", "$root\src\wmr_decode.c", "$root\src\wmr_controller_driver.c", "$root\src\wmr_psvr2.c", "$root\src\wmr_switch.c"
& $cc[0] $cc[1..($cc.Length)] -std=c99 -Wall -Wextra -Wconversion "-I$root\src" $batchSources -o $exeBatch
if ($LASTEXITCODE -ne 0) { throw "compile failed (batch)" }
& $exeBatch
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$exeLevers = Join-Path ([System.IO.Path]::GetTempPath()) "wmr_test_levers.exe"
& $cc[0] $cc[1..($cc.Length)] -std=c99 -Wall -Wextra -Wconversion "-I$root\src" "$root\tests\test_levers.c" "$root\src\wmr_levers.c" -o $exeLevers
if ($LASTEXITCODE -ne 0) { throw "compile failed (levers)" }
& $exeLevers
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$exeLeversOn = Join-Path ([System.IO.Path]::GetTempPath()) "wmr_test_levers_on.exe"
& $cc[0] $cc[1..($cc.Length)] -std=c99 -Wall -Wextra -Wconversion -DWMR_CFG_TEST_LEVERS=1 "-I$root\src" "$root\tests\test_levers.c" "$root\src\wmr_levers.c" -o $exeLeversOn
if ($LASTEXITCODE -ne 0) { throw "compile failed (levers image)" }
& $exeLeversOn
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$exeBatchOn = Join-Path ([System.IO.Path]::GetTempPath()) "wmr_test_batch_on.exe"
& $cc[0] $cc[1..($cc.Length)] -std=c99 -Wall -Wextra -Wconversion -DWMR_CFG_TEST_LEVERS=1 "-I$root\src" $batchSources -o $exeBatchOn
if ($LASTEXITCODE -ne 0) { throw "compile failed (batch image)" }
& $exeBatchOn
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$exeEcho = Join-Path ([System.IO.Path]::GetTempPath()) "wmr_test_echo.exe"
& $cc[0] $cc[1..($cc.Length)] -std=c99 -Wall -Wextra -Wconversion "-I$root\src" "$root\tests\test_echo.c" "$root\src\wmr_echo.c" -o $exeEcho
if ($LASTEXITCODE -ne 0) { throw "compile failed (echo)" }
& $exeEcho
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$exeCfg = Join-Path ([System.IO.Path]::GetTempPath()) "wmr_test_cfg.exe"
& $cc[0] $cc[1..($cc.Length)] -std=c99 -Wall -Wextra -Wconversion "-I$root\src" "$root\tests\test_cfg.c" "$root\src\wmr_cfg.c" -o $exeCfg
if ($LASTEXITCODE -ne 0) { throw "compile failed (cfg)" }
& $exeCfg
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$exeDisc = Join-Path ([System.IO.Path]::GetTempPath()) "wmr_test_discovery.exe"
& $cc[0] $cc[1..($cc.Length)] -std=c99 -Wall -Wextra -Wconversion "-I$root\src" "$root\tests\test_discovery.c" "$root\src\wmr_discovery.c" "$root\src\wmr_controller_driver.c" "$root\src\wmr_psvr2.c" "$root\src\wmr_switch.c" "$root\src\wmr_decoded.c" "$root\src\wmr_decode.c" -o $exeDisc
if ($LASTEXITCODE -ne 0) { throw "compile failed (discovery)" }
& $exeDisc
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$exeLog = Join-Path ([System.IO.Path]::GetTempPath()) "wmr_test_log.exe"
& $cc[0] $cc[1..($cc.Length)] -std=c99 -Wall -Wextra -Wconversion "-I$root\src" "$root\tests\test_log.c" -o $exeLog
if ($LASTEXITCODE -ne 0) { throw "compile failed (log)" }
& $exeLog
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$exeDiag = Join-Path ([System.IO.Path]::GetTempPath()) "wmr_test_diag.exe"
& $cc[0] $cc[1..($cc.Length)] -std=c99 -Wall -Wextra -Wconversion "-I$root\src" "$root\tests\test_diag.c" "$root\src\wmr_devloss.c" "$root\src\wmr_diag.c" -o $exeDiag
if ($LASTEXITCODE -ne 0) { throw "compile failed (diag)" }
& $exeDiag
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$exeLed = Join-Path ([System.IO.Path]::GetTempPath()) "wmr_test_status_led.exe"
& $cc[0] $cc[1..($cc.Length)] -std=c99 -Wall -Wextra -Wconversion "-I$root\src" "$root\tests\test_status_led.c" "$root\src\wmr_status_led.c" -o $exeLed
if ($LASTEXITCODE -ne 0) { throw "compile failed (status led)" }
& $exeLed
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$exeHid = Join-Path ([System.IO.Path]::GetTempPath()) "wmr_test_hid.exe"
& $cc[0] $cc[1..($cc.Length)] -std=c99 -Wall -Wextra -Wconversion "-I$root\src" "$root\tests\test_hid.c" "$root\src\wmr_hid.c" "$root\src\wmr_decoded.c" "$root\src\wmr_decode.c" "$root\src\wmr_controller_driver.c" "$root\src\wmr_psvr2.c" "$root\src\wmr_switch.c" -lm -o $exeHid
if ($LASTEXITCODE -ne 0) { throw "compile failed (hid)" }
& $exeHid "$root\tests\vectors\hid_gamepad.txt" "$root\tests\vectors\hid_report_descriptor.txt"
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$exeCtrl = Join-Path ([System.IO.Path]::GetTempPath()) "wmr_test_ctrl.exe"
& $cc[0] $cc[1..($cc.Length)] -std=c99 -Wall -Wextra -Wconversion "-I$root\src" "$root\tests\test_ctrl.c" "$root\src\wmr_ctrl.c" -o $exeCtrl
if ($LASTEXITCODE -ne 0) { throw "compile failed (ctrl)" }
& $exeCtrl
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$exeSecure = Join-Path ([System.IO.Path]::GetTempPath()) "wmr_test_secure.exe"
& $cc[0] $cc[1..($cc.Length)] -std=c99 -Wall -Wextra -Wconversion "-I$root\src" "$root\tests\test_secure.c" "$root\src\wmr_secure.c" -o $exeSecure
if ($LASTEXITCODE -ne 0) { throw "compile failed (secure)" }
& $exeSecure
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$exeLinkwait = Join-Path ([System.IO.Path]::GetTempPath()) "wmr_test_linkwait.exe"
& $cc[0] $cc[1..($cc.Length)] -std=c99 -Wall -Wextra -Wconversion "-I$root\src" "$root\tests\test_linkwait.c" "$root\src\wmr_linkwait.c" -o $exeLinkwait
if ($LASTEXITCODE -ne 0) { throw "compile failed (link wait)" }
& $exeLinkwait
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
$exeController = Join-Path ([System.IO.Path]::GetTempPath()) "wmr_test_controller.exe"
$controllerSources = "$root\tests\test_controller.c", "$root\tests\host_stubs\controller_stubs.c", "$root\src\wmr_controller.c", "$root\src\wmr_cfg.c", "$root\src\wmr_log.c", "$root\src\wmr_linkwait.c", "$root\src\wmr_discovery.c", "$root\src\wmr_controller_driver.c", "$root\src\wmr_psvr2.c", "$root\src\wmr_switch.c", "$root\src\wmr_decoded.c", "$root\src\wmr_decode.c", "$root\src\wmr_levers.c"
& $cc[0] $cc[1..($cc.Length)] -std=c99 -Wall -Wextra -Wconversion -DWMR_CFG_DISCOVERY_AUTOSTART=0 "-I$root\src" "-I$root\tests\host_stubs" $controllerSources -lm -o $exeController
if ($LASTEXITCODE -ne 0) { throw "compile failed (controller)" }
& $exeController
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }
exit $protocolStatus
