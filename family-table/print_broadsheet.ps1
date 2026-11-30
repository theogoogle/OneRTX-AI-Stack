# Silent single-page A4 print helper for "The Family Table" (native Windows .NET PrintDocument).
# Requires zero third-party PDF print utilities and suppresses all Windows print dialogs.
# Usage:
#   powershell -ExecutionPolicy Bypass -File print_broadsheet.ps1 -ImagePath <png> -PrinterName "<name>" [-ClearStaleJobs] [-DryRun]
param(
    [Parameter(Mandatory = $true)][string]$ImagePath,
    [Parameter(Mandatory = $true)][string]$PrinterName,
    [string]$DocumentName = 'The Family Table',
    [string]$PaperSize = 'A4',
    [switch]$Duplex,
    [switch]$Grayscale,
    [switch]$ClearStaleJobs,
    [switch]$SkipIfOffline,
    [switch]$DryRun
)
$ErrorActionPreference = 'Stop'

function Emit-Result($obj) {
    $obj | ConvertTo-Json -Compress -Depth 4
}

if (-not (Test-Path -LiteralPath $ImagePath)) {
    Emit-Result @{ ok = $false; error = "Print image not found: $ImagePath" }
    exit 1
}

$printer = Get-Printer -Name $PrinterName -ErrorAction SilentlyContinue
if (-not $printer) {
    Emit-Result @{ ok = $false; error = "Windows printer not found: $PrinterName" }
    exit 1
}

$statusStr = [string]$printer.PrinterStatus
$offlineStates = @('Offline', 'Error', 'PaperOut', 'PaperJam', 'NoToner', 'DoorOpen', 'NotAvailable')
if ($SkipIfOffline -and ($offlineStates -contains $statusStr)) {
    Emit-Result @{
        ok = $false
        skipped = $true
        printer = $PrinterName
        printer_status = $statusStr
        reason = "printer_unavailable ($statusStr)"
    }
    exit 0
}

$cleared = 0
if ($ClearStaleJobs -and -not $DryRun) {
    try {
        $stale = Get-PrintJob -PrinterName $PrinterName -ErrorAction SilentlyContinue |
            Where-Object { $_.DocumentName -like 'The Family Table*' }
        foreach ($job in $stale) {
            Remove-PrintJob -InputObject $job -ErrorAction SilentlyContinue
            $cleared++
        }
    } catch {
        # Best effort: continue even if spooler refuses job enumeration
    }
}

Add-Type -AssemblyName System.Drawing

$img = $null
$pd = $null
try {
    $img = [System.Drawing.Image]::FromFile((Resolve-Path -LiteralPath $ImagePath).Path)
    $pd = New-Object System.Drawing.Printing.PrintDocument
    $pd.PrinterSettings.PrinterName = $PrinterName
    if (-not $pd.PrinterSettings.IsValid) {
        Emit-Result @{ ok = $false; error = "PrinterSettings invalid for: $PrinterName" }
        exit 1
    }

    $pd.DocumentName = $DocumentName
    $pd.PrintController = New-Object System.Drawing.Printing.StandardPrintController
    $pd.DefaultPageSettings.Landscape = $false
    $pd.DefaultPageSettings.Color = (-not $Grayscale)

    if ($Duplex -and $pd.PrinterSettings.CanDuplex) {
        $pd.PrinterSettings.Duplex = [System.Drawing.Printing.Duplex]::Vertical
    } else {
        $pd.PrinterSettings.Duplex = [System.Drawing.Printing.Duplex]::Simplex
    }

    # Select requested paper size (default A4)
    $chosenPaper = $null
    foreach ($ps in $pd.PrinterSettings.PaperSizes) {
        if ($PaperSize -eq 'A4' -and $ps.Kind -eq [System.Drawing.Printing.PaperKind]::A4) {
            $chosenPaper = $ps
            break
        }
        if ($ps.PaperName -match [regex]::Escape($PaperSize)) {
            $chosenPaper = $ps
            break
        }
    }
    if ($chosenPaper) {
        $pd.DefaultPageSettings.PaperSize = $chosenPaper
    }

    # ~7.1mm (28 hundredths of an inch) clean margins all around (safe for Epson ET-2750 3mm hardware margins)
    $margin = 28
    $pd.DefaultPageSettings.Margins = New-Object System.Drawing.Printing.Margins($margin, $margin, $margin, $margin)

    $paperW = $pd.DefaultPageSettings.PaperSize.Width
    $paperH = $pd.DefaultPageSettings.PaperSize.Height
    $availW = [double]($paperW - (2 * $margin))
    $availH = [double]($paperH - (2 * $margin))
    $scale = [Math]::Min($availW / [double]$img.Width, $availH / [double]$img.Height)
    $drawW = [int][Math]::Round($img.Width * $scale)
    $drawH = [int][Math]::Round($img.Height * $scale)
    $drawX = [int][Math]::Round($margin + (($availW - $drawW) / 2.0))
    $drawY = [int][Math]::Round($margin + (($availH - $drawH) / 2.0))
    $effDpi = [int][Math]::Round($img.Width / ($drawW / 100.0))

    if ($DryRun) {
        Emit-Result @{
            ok = $true
            dry_run = $true
            printer = $PrinterName
            printer_status = $statusStr
            paper = $pd.DefaultPageSettings.PaperSize.PaperName
            color = $pd.DefaultPageSettings.Color
            duplex = [string]$pd.PrinterSettings.Duplex
            image_px = @($img.Width, $img.Height)
            draw_box_100th_in = @($drawX, $drawY, $drawW, $drawH)
            effective_dpi = $effDpi
        }
        exit 0
    }

    $script:ftImg = $img
    $script:ftMargin = $margin
    $pd.add_PrintPage({
        param($sender, $e)
        $g = $e.Graphics
        $g.InterpolationMode = [System.Drawing.Drawing2D.InterpolationMode]::HighQualityBicubic
        $g.SmoothingMode = [System.Drawing.Drawing2D.SmoothingMode]::HighQuality
        $g.PixelOffsetMode = [System.Drawing.Drawing2D.PixelOffsetMode]::HighQuality
        $g.CompositingQuality = [System.Drawing.Drawing2D.CompositingQuality]::HighQuality

        $b = $e.MarginBounds
        $sc = [Math]::Min([double]$b.Width / [double]$script:ftImg.Width, [double]$b.Height / [double]$script:ftImg.Height)
        $w = [int][Math]::Round($script:ftImg.Width * $sc)
        $h = [int][Math]::Round($script:ftImg.Height * $sc)
        $x = [int][Math]::Round($b.Left + (($b.Width - $w) / 2.0))
        $y = [int][Math]::Round($b.Top + (($b.Height - $h) / 2.0))
        $rect = New-Object System.Drawing.Rectangle($x, $y, $w, $h)
        $g.DrawImage($script:ftImg, $rect)
        $e.HasMorePages = $false
    })

    $pd.Print()

    Emit-Result @{
        ok = $true
        printed = $true
        printer = $PrinterName
        printer_status = $statusStr
        paper = $pd.DefaultPageSettings.PaperSize.PaperName
        color = $pd.DefaultPageSettings.Color
        duplex = [string]$pd.PrinterSettings.Duplex
        cleared_stale_jobs = $cleared
        effective_dpi = $effDpi
        document_name = $DocumentName
    }
    exit 0
} catch {
    Emit-Result @{
        ok = $false
        printer = $PrinterName
        printer_status = $statusStr
        error = $_.Exception.Message
    }
    exit 1
} finally {
    if ($pd) { $pd.Dispose() }
    if ($img) { $img.Dispose() }
}
