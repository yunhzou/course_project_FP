"""Create the results figure from measured source and diff counts."""
import csv
from pathlib import Path
from reportlab.pdfgen import canvas
from reportlab.lib.colors import HexColor
root=Path(__file__).resolve().parent
rows=list(csv.DictReader((root/'measurements.csv').open()))
c=canvas.Canvas(str(root/'figure.pdf'),pagesize=(480,142))
c.setTitle('Where duplication appeared and how much code changed')
def label(x,y,s,size=9,bold=False,color='#172C34'):
    c.setFillColor(HexColor(color));c.setFont('Helvetica-Bold' if bold else 'Helvetica',size);c.drawString(x,y,s)
for x,title,subtitle in [(0,'Input handling before the change','Copies of the input-reading code at step 5'),(242,'Patch for the ticket request','Source lines added + removed')]:
    label(x,128,title,11,True);label(x,111,subtitle,8)
for i,run in enumerate(['A1','A2','B1','B2']):
    y=87-i*22
    a=next(r for r in rows if r['collection']=='runs' and r['run']==run and r['stage']=='5')
    b=next(r for r in rows if r['collection']=='boundary-runs' and r['run']==run)
    for offset,n,scale in [(0,int(a['input_reads']),23),(242,int(b['added'])+int(b['deleted']),4)]:
        label(offset,y,('Ordinary ' if run[0]=='A' else 'Review ')+run[1],8)
        c.setFillColor(HexColor('#A95031' if run[0]=='A' else '#16736A'))
        c.rect(offset+51,y-1,n*scale,9,fill=1,stroke=0)
        label(offset+55+n*scale,y,str(n),8,True)
c.showPage();c.save()
