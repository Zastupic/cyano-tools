param([string]$Folder)
# Real-Excel check for exported workbooks (used by tests/e2e/test_review_pack.py; Windows + Excel).
# Opens every .xlsx in $Folder (and params_summary.xlsx inside each .zip) in a separate, invisible
# Excel instance. Excel writes a repair log (error*.xml in %TEMP%) whenever it has to repair a
# file; a new log after opening a file = the file would show the repair warning to a user.
$ErrorActionPreference = 'Stop'
$tmp = [IO.Path]::GetTempPath()
$work = Join-Path $tmp ('xlcheck_' + [guid]::NewGuid().ToString('N'))
New-Item -ItemType Directory -Path $work | Out-Null

$files = @(Get-ChildItem -Path $Folder -Filter *.xlsx | Where-Object { $_.Name -notlike '~$*' } | ForEach-Object { $_.FullName })
Add-Type -AssemblyName System.IO.Compression.FileSystem
foreach ($z in Get-ChildItem -Path $Folder -Filter *.zip) {
    $arch = [IO.Compression.ZipFile]::OpenRead($z.FullName)
    foreach ($e in $arch.Entries | Where-Object { $_.Name -like '*.xlsx' }) {
        $dest = Join-Path $work ($z.BaseName + '__' + $e.Name)
        [IO.Compression.ZipFileExtensions]::ExtractToFile($e, $dest, $true)
        $files += $dest
    }
    $arch.Dispose()
}

try { $xl = New-Object -ComObject Excel.Application }
catch { 'EXCEL NOT AVAILABLE'; Remove-Item -Recurse -Force $work; exit 3 }
$xl.Visible = $false
$xl.DisplayAlerts = $false
$xl.AskToUpdateLinks = $false
$bad = 0
try {
    foreach ($f in $files) {
        $before = @(Get-ChildItem -Path $tmp -Filter 'error*.xml' -ErrorAction SilentlyContinue | ForEach-Object { $_.FullName })
        $status = 'OK'
        $detail = ''
        try {
            # With alerts off Excel repairs without a dialog and writes the repair log
            $wb = $xl.Workbooks.Open($f, 0, $true)
            $sheets = $wb.Worksheets.Count
            $charts = 0
            foreach ($ws in $wb.Worksheets) { $charts += $ws.ChartObjects().Count }
            $wb.Close($false)
            $detail = "$sheets sheets, $charts native charts"
        } catch {
            $status = 'OPEN FAILED'
            $detail = $_.Exception.Message
        }
        Start-Sleep -Milliseconds 300
        $new = @(Get-ChildItem -Path $tmp -Filter 'error*.xml' -ErrorAction SilentlyContinue |
                 Where-Object { $before -notcontains $_.FullName })
        if ($new.Count -gt 0) {
            $status = 'REPAIRED'
            $detail = ($new | ForEach-Object {
                ([xml](Get-Content $_.FullName -Raw)).recoveryLog.InnerText -replace '\s+', ' '
            }) -join ' | '
        }
        if ($status -ne 'OK') { $bad++ }
        '{0,-11} {1}  ({2})' -f $status, (Split-Path $f -Leaf), $detail
    }
} finally {
    $xl.Quit()
    [void][Runtime.InteropServices.Marshal]::ReleaseComObject($xl)
    [GC]::Collect(); [GC]::WaitForPendingFinalizers()
    Remove-Item -Recurse -Force $work
}
"--- $($files.Count) workbooks checked, $bad with problems"
