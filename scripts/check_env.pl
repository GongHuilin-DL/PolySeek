$ErrorActionPreference='SilentlyContinue'
$f='C:\Users\gongh\miniconda3\envs\animatediff\lib\site-packages\onnxruntime\capi\onnxruntime_providers_cuda.dll'
$fs=[System.IO.File]::OpenRead($f); $br=New-Object System.IO.BinaryReader($fs)
$br.BaseStream.Seek(0x3C,'Begin') | Out-Null; $pe=$br.ReadInt32()
$br.BaseStream.Seek($pe+4,'Begin') | Out-Null; $magic=$br.ReadUInt16()
$opt=$br.BaseStream.Position; $br.BaseStream.Seek($opt+96,'Begin') | Out-Null
$impRva=$br.ReadInt32()
$br.BaseStream.Seek($opt+240,'Begin') | Out-Null
$sec=$br.BaseStream.Position; $secs=@()
for($i=0;$i -lt 8;$i++){ $n=$br.ReadBytes(8); $vs=$br.ReadInt32(); $va=$br.ReadInt32(); $rs=$br.ReadInt32(); $rr=$br.ReadInt32(); $br.BaseStream.Seek(12,'Current') | Out-Null; if($vs -gt 0){$secs+=,[pscustomobject]@{VA=$va;VS=$vs;Raw=$rr}} }
function R2O($rva){ foreach($s in $secs){ if($rva -ge $s.VA -and $rva -lt $s.VA+$s.VS){ return $s.Raw+($rva-$s.VA) } } return 0 }
$br.BaseStream.Seek((R2O $impRva),'Begin') | Out-Null
$names=@()
while($true){ $oft=$br.ReadInt32(); $br.ReadInt32()|Out-Null; $br.ReadInt32()|Out-Null; $nm=$br.ReadInt32(); $br.ReadInt32()|Out-Null; if($oft -eq 0){break}
  $o=R2O $nm; if($o -gt 0){ $p=$br.BaseStream.Position; $br.BaseStream.Seek($o,'Begin')|Out-Null; $s=''; while(($c=$br.ReadByte()) -ne 0){$s+=[char]$c}; $names+=$s; $br.BaseStream.Seek($p,'Begin')|Out-Null } }
$br.Close(); $names