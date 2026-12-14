import zipfile,sys,xml.etree.ElementTree as ET
from pathlib import Path
root=Path(sys.argv[1])
with zipfile.ZipFile(root/"w4a8_mlp.xo") as a, zipfile.ZipFile(root/sys.argv[2]) as b:
 for z in (a,b):
  assert z.testzip() is None
  x=ET.fromstring(z.read('w4a8_mlp/kernel.xml'))
  y=ET.parse('reports/kernel.xml').getroot()
  for u,v in zip(x.iter(),y.iter(),strict=True):
   assert u.tag==v.tag
   if u.attrib!=v.attrib: print(u.tag, set(u.attrib.items())^set(v.attrib.items()))
   for k in ('name','port','offset','size','id','hwControlProtocol','dataWidth','type','mode'):
    assert u.get(k)==v.get(k),k
  for n in ['mlp_postprocess.cpp','w4a8_mlp.cpp']:
   assert z.read('w4a8_mlp/cpu_sources/'+n)==Path(n).read_bytes()
  comp=next(n for n in z.namelist() if n.endswith('/component.xml'))
  base=comp[:-len('component.xml')]
  paths=[base+n.text for n in ET.fromstring(z.read(comp)).findall('.//{*}file/{*}name')]
  assert paths and all(p in z.namelist() for p in paths)
  print(Path(z.filename).name, len(paths), 'IP references OK, CRC, sources and kernel.xml OK')
 def component(z):
  node=ET.fromstring(z.read(comp))
  node.find('.//{*}coreCreationDateTime').text='normalized'
  return ET.tostring(node)
 assert component(a)==component(b)
 print("component.xml matches after excluding creation timestamp")
 for p in paths+['w4a8_mlp/kernel.json','w4a8_mlp/kernel.xml']:
  assert a.read(p)==b.read(p),p
 print('IP files and kernel metadata identical')
