$ErrorActionPreference = "Stop"

$Work = "C:\Users\丁\Documents\Codex\2026-12-09\new-chat-3\work"
$OutDir = "C:\Users\丁\Documents\Codex\2026-12-09\new-chat-3\outputs"
$V27 = "$Work\v27"
$JDK = "C:\tmp\apkbuild\tools\jdk-17.0.21.1+2\bin"
$env:JAVA_HOME = "C:\tmp\apkbuild\tools\jdk-17.0.21.1+2"
$SDK = "C:\tmp\apkbuild\sdk"
$BT = "$SDK\build-tools\34.0.0"
$AndroidJar = "$SDK\platforms\android-34\android.jar"
$Deps = "$Work\libs\smali-dexlib2.jar;$Work\libs\guava.jar;$Work\libs\failureaccess.jar"
$Py313 = "C:\Users\丁\.workbuddy\binaries\python\versions\3.13.12\python.exe"
$Keystore = "C:\Users\丁\.android\debug.keystore"

$NativeClasses = "$V27\build\native-classes"
$HelperDex = "$V27\build\helper-dex"
$PatchClasses = "$V27\build\patch-classes"

foreach ($d in @($NativeClasses, $HelperDex, $PatchClasses)) {
    if (Test-Path $d) { Remove-Item -Recurse -Force $d }
    New-Item -ItemType Directory -Force -Path $d | Out-Null
}

Write-Host "[1/6] Compiling DoctorV27Native.java..."
& "$JDK\javac.exe" -encoding UTF-8 -source 17 -target 17 -nowarn -cp $AndroidJar -d $NativeClasses "$V27\java\DoctorV27Native.java"
if ($LASTEXITCODE -ne 0) { throw "javac DoctorV27Native failed" }

& "$JDK\jar.exe" cf "$V27\build\v27-native.jar" -C $NativeClasses .
if ($LASTEXITCODE -ne 0) { throw "jar failed" }

Write-Host "[2/6] Dexing DoctorV27Native via d8..."
& "$BT\d8.bat" --lib $AndroidJar --min-api 29 --output $HelperDex "$V27\build\v27-native.jar"
if ($LASTEXITCODE -ne 0) { throw "d8 failed" }

Write-Host "[3/6] Compiling & running DoctorV27Patch (dexlib2)..."
& "$JDK\javac.exe" -encoding UTF-8 -source 17 -target 17 -nowarn -cp $Deps -d $PatchClasses "$V27\java\DoctorV27Patch.java"
if ($LASTEXITCODE -ne 0) { throw "javac DoctorV27Patch failed" }

& "$JDK\java.exe" -cp "$PatchClasses;$Deps" DoctorV27Patch "$Work\landscape.dex" "$HelperDex\classes.dex" "$V27\build\v27.dex"
if ($LASTEXITCODE -ne 0) { throw "DoctorV27Patch failed" }

Write-Host "[4/6] Building unsigned v2.9 APKs (Universal + arm64-only) with Python 3.13..."
$BaseApk = "$Work\doctor-2.6.apk"
if (-not (Test-Path $BaseApk)) { $BaseApk = "$OutDir\CyberOrigin设备医生.apk" }
if (-not (Test-Path $OutDir)) { New-Item -ItemType Directory -Force -Path $OutDir | Out-Null }
& $Py313 "$V27\build_v27.py" --base $BaseApk --dex "$V27\build\v27.dex" --web "$Work\device-doctor\src\assets\web" --py "$V27\py" --out "$V27\build\doctor-2.9-unsigned.apk" --version-name 2.9 --version-code 19
if ($LASTEXITCODE -ne 0) { throw "build v2.9 universal failed" }

& $Py313 "$V27\build_v27.py" --base $BaseApk --dex "$V27\build\v27.dex" --web "$Work\device-doctor\src\assets\web" --py "$V27\py" --out "$V27\build\doctor-2.9-arm64-unsigned.apk" --arm64-only --version-name 2.9 --version-code 19
if ($LASTEXITCODE -ne 0) { throw "build v2.9 arm64 failed" }

Write-Host "[5/6] Signing v2.9 APKs with apksigner..."
$OutUniv = "$OutDir\CyberOrigin设备医生-v2.9.apk"
$OutArm64 = "$OutDir\CyberOrigin设备医生-v2.9-arm64精简版.apk"

& "$BT\apksigner.bat" sign --ks $Keystore --ks-key-alias androiddebugkey --ks-pass pass:android --key-pass pass:android --v4-signing-enabled false --out $OutUniv "$V27\build\doctor-2.9-unsigned.apk"
if ($LASTEXITCODE -ne 0) { throw "apksigner universal failed" }

& "$BT\apksigner.bat" sign --ks $Keystore --ks-key-alias androiddebugkey --ks-pass pass:android --key-pass pass:android --v4-signing-enabled false --out $OutArm64 "$V27\build\doctor-2.9-arm64-unsigned.apk"
if ($LASTEXITCODE -ne 0) { throw "apksigner arm64 failed" }

Write-Host "[6/6] Verifying APK signatures..."
& "$BT\apksigner.bat" verify --verbose $OutUniv
if ($LASTEXITCODE -ne 0) { throw "verify universal failed" }

& "$BT\apksigner.bat" verify --verbose $OutArm64
if ($LASTEXITCODE -ne 0) { throw "verify arm64 failed" }

Write-Host "ALL BUILDS SUCCEEDED!"
Get-Item $OutUniv, $OutArm64 | Select-Object Name, Length
