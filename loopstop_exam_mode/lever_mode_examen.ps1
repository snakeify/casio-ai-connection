# lever_mode_examen.ps1
# -----------------------------------------------------------------------------
# Veilleur USB pour la Casio Graph 35+E II : desactive le mode examen tout seul
# quand on branche la calc au PC.
#
# Comment ca marche :
#   La calc quitte le mode examen quand elle est branchee a un vrai PC en
#   mode Cle USB et que le PC ecrit sur son lecteur. Ce script tourne en
#   boucle ; des qu'il voit la calc en Cle USB, il fait l'echange :
#     1. cree le dossier _CIATMP1
#     2. le supprime
#     3. cree le dossier _CIATMP2
#     4. le supprime (rangement)
#   Il ne touche a rien d'autre : seulement ces deux dossiers a lui.
#   Une seule fois par branchement.
#
# Seule etape a la main : quand on branche, choisir "Cle USB" sur la calc.
# La LED d'examen s'eteint : la sortie du mode examen se voit, rien n'est cache.
#
# Lancer :   powershell -ExecutionPolicy Bypass -File lever_mode_examen.ps1
# Test :     ajouter -UneFois pour s'arreter apres le premier echange.
# -----------------------------------------------------------------------------

param([switch]$UneFois)

$VID        = '07CF'      # Casio
$PID_CALCIA = '6101'      # mode CalcIA (add-in)
$PID_FLASH  = '6102'      # mode Cle USB (stockage de masse)
$TMP        = @('_CIATMP1', '_CIATMP2')

$etat = 'init'
$fini = $false

function Get-CasioLetter {
    # 1) le disque USB dont le nom contient CASIO
    try {
        $d = Get-Disk -ErrorAction Stop | Where-Object {
            $_.BusType -eq 'USB' -and $_.FriendlyName -match 'CASIO'
        } | Select-Object -First 1
        if ($d) {
            $p = Get-Partition -DiskNumber $d.Number -ErrorAction SilentlyContinue |
                 Where-Object { $_.DriveLetter } | Select-Object -First 1
            if ($p) { return [string]$p.DriveLetter }
        }
    } catch {}
    # 2) repli : un volume amovible minuscule (la calc fait ~3 Mo)
    try {
        $v = Get-Volume -ErrorAction Stop | Where-Object {
            $_.DriveType -eq 'Removable' -and $_.DriveLetter -and $_.Size -gt 0 -and $_.Size -lt 8MB
        } | Select-Object -First 1
        if ($v) { return [string]$v.DriveLetter }
    } catch {}
    return $null
}

function Invoke-Echange([string]$lettre) {
    $racine = "${lettre}:\"
    $un   = Join-Path $racine $TMP[0]
    $deux = Join-Path $racine $TMP[1]
    try {
        # restes d'un echange interrompu
        foreach ($t in $TMP) {
            $p = Join-Path $racine $t
            if (Test-Path $p) { Remove-Item $p -Recurse -Force -ErrorAction Stop }
        }
        New-Item -ItemType Directory -Path $un -ErrorAction Stop | Out-Null
        Write-VolumeCache $lettre
        Start-Sleep -Seconds 1
        Remove-Item $un -ErrorAction Stop
        Write-VolumeCache $lettre
        Start-Sleep -Seconds 1
        New-Item -ItemType Directory -Path $deux -ErrorAction Stop | Out-Null
        Write-VolumeCache $lettre
        Start-Sleep -Seconds 2
        Remove-Item $deux -ErrorAction Stop
        Write-VolumeCache $lettre
        return $true
    } catch {
        Write-Host "      Echec : $($_.Exception.Message)" -ForegroundColor Red
        return $false
    }
}

Write-Host ""
Write-Host "Veilleur mode examen - Graph 35+E II" -ForegroundColor Cyan
Write-Host "Branche ta calc et choisis Cle USB. Ctrl+C pour arreter." -ForegroundColor DarkGray
Write-Host ""

while ($true) {
    $dev = Get-PnpDevice -PresentOnly -ErrorAction SilentlyContinue |
           Where-Object { $_.InstanceId -match "VID_$VID" } | Select-Object -First 1

    if (-not $dev)                                    { $nouvel = 'absent' }
    elseif ($dev.InstanceId -match "PID_$PID_FLASH")  { $nouvel = 'flash' }
    elseif ($dev.InstanceId -match "PID_$PID_CALCIA") { $nouvel = 'calcia' }
    else                                              { $nouvel = 'autre' }

    if ($nouvel -ne $etat) {
        $etat = $nouvel
        $h = (Get-Date).ToString('HH:mm:ss')
        switch ($etat) {
            'absent' { Write-Host "[$h] Aucune calc branchee." -ForegroundColor DarkGray }
            'calcia' {
                Write-Host "[$h] Calc branchee en mode CalcIA : je n'y touche pas." -ForegroundColor DarkGray
            }
            'autre' {
                Write-Host "[$h] Calc branchee ($($dev.InstanceId))." -ForegroundColor Yellow
                Write-Host "      Choisis Cle USB sur la calc."
            }
            'flash' {
                Write-Host "[$h] Calc en Cle USB, j'attends le lecteur..." -ForegroundColor Green
                $lettre = $null
                for ($i = 0; $i -lt 20 -and -not $lettre; $i++) {
                    $lettre = Get-CasioLetter
                    if (-not $lettre) { Start-Sleep -Milliseconds 500 }
                }
                if (-not $lettre) {
                    Write-Host "      Lecteur introuvable : ouvre l'Explorateur puis rebranche." -ForegroundColor Yellow
                } elseif (Invoke-Echange $lettre) {
                    Write-Host "      Echange fait sur ${lettre}: -> mode examen desactive." -ForegroundColor Green
                    Write-Host "      (La LED doit s'etre eteinte. Sinon : ejecte puis debranche.)"
                    if ($UneFois) { $fini = $true }
                }
            }
        }
    }

    if ($fini) { break }   # (un break dans le switch ne sortirait que du switch)
    Start-Sleep -Milliseconds 1200
}
