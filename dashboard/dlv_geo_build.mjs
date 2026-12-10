// Builds dashboard/dlv_geo.json: the pre-projected map for the soybean oil delivery card (states, territories, defining lines, plants, other crush plants).
// Run from a folder with: npm i topojson-client topojson-simplify d3-geo @turf/bbox-clip us-atlas ; then: node dlv_geo_build.mjs dlv_geo.json dlv_crush.json
import fs from 'fs';
import {feature} from 'topojson-client';
import {presimplify, simplify, quantile} from 'topojson-simplify';
import {geoConicEqualArea, geoPath, geoArea} from 'd3-geo';
import bboxClip from '@turf/bbox-clip';
let us=JSON.parse(fs.readFileSync('node_modules/us-atlas/states-10m.json'));
us=presimplify(us);us=simplify(us,quantile(us,0.4));
const states=feature(us,us.objects.states).features;
const byName=Object.fromEntries(states.map(f=>[f.properties.name,f]));
const fix=(f)=>{if(geoArea(f)>2*Math.PI){const g=f.geometry;const rev=r=>r.slice().reverse();
  if(g.type==='Polygon')g.coordinates=g.coordinates.map(rev);else g.coordinates=g.coordinates.map(p=>p.map(rev));}return f};
// view: the delivery region with a little context around it
const L0=-98.45,L1=-84.0,B0=37.3,B1=45.95;
const ring=[];for(let i=0;i<=20;i++)ring.push([L0+(L1-L0)*i/20,B0]);for(let i=0;i<=10;i++)ring.push([L1,B0+(B1-B0)*i/10]);
for(let i=20;i>=0;i--)ring.push([L0+(L1-L0)*i/20,B1]);for(let i=10;i>=0;i--)ring.push([L0,B0+(B1-B0)*i/10]);
const frame=fix({type:'Feature',geometry:{type:'Polygon',coordinates:[ring]}});
const W=900;
let proj=geoConicEqualArea().parallels([37,46]).rotate([91,0]).fitWidth(W,frame);
// crop to the frame's inner box so the corners are filled with land, not blank
const pth0=geoPath(proj);const [[x0,y0],[x1,y1]]=pth0.bounds(frame);
const topY=Math.max(...[[L0,B1],[L1,B1]].map(p=>proj(p)[1])), botY=Math.min(...[[L0,B0],[L1,B0],[(L0+L1)/2,B0]].map(p=>proj(p)[1]));
const H=Math.round(botY-topY);
proj=proj.translate([proj.translate()[0],proj.translate()[1]-topY]).clipExtent([[0,0],[W,H]]);
const path=geoPath(proj).digits(1);
const clip=(name,bb)=>fix(bboxClip(byName[name],bb));
const T={
 Illinois:[clip('Illinois',[-92,38.0,-87,43])],
 Eastern:[clip('Indiana',[-89,38.0,-84.0,42.5]),clip('Kentucky',[-89.6,38.0,-84.82,39.3])],
 'Eastern Iowa':[clip('Iowa',[-93.8333,40,-89,44])],
 Western:[clip('Iowa',[-97,40,-93.8333,44]),clip('Nebraska',[-97.0,39.9,-95,43.1])],
 Southwest:[clip('Missouri',[-96,38.0,-89,41]),clip('Kansas',[-97.0,38.0,-94.5,40.1])],
 Northern:[clip('Minnesota',[-98,43.4,-89,45.1667]),clip('South Dakota',[-97.0,42.4,-96.3,45.1667])]
};
const P=(lon,lat)=>proj([lon,lat]).map(v=>Math.round(v*10)/10);
const terr={};for(const [k,f] of Object.entries(T))terr[k]=f.map(x=>path(x)).join('');
// label anchors (lon, lat), placed in open ground away from the plants
const tlab={Illinois:P(-89.05,39.25),Eastern:P(-85.95,39.35),'Eastern Iowa':P(-91.45,43.1),Western:P(-95.15,41.9),Southwest:P(-92.6,38.75),Northern:P(-94.75,44.62)};
const names=Object.keys(byName).filter(n=>path(byName[n]));
const st=names.map(n=>[n,path(byName[n])]).filter(([,d])=>d&&d.length>8);
const ABBR={Illinois:'IL',Indiana:'IN',Iowa:'IA',Missouri:'MO',Kansas:'KS',Nebraska:'NE','South Dakota':'SD','North Dakota':'ND',Minnesota:'MN',Wisconsin:'WI',Michigan:'MI',Ohio:'OH',Kentucky:'KY',Oklahoma:'OK',Arkansas:'AR',Tennessee:'TN','West Virginia':'WV',Colorado:'CO'};
// state name labels where the state has open ground in view
const lab={Wisconsin:P(-89.6,44.2),Michigan:P(-85.0,43.9),Ohio:P(-84.35,41.1),Kentucky:P(-86.0,37.55),'South Dakota':P(-98.0,44.2),Nebraska:P(-97.75,41.5),Kansas:P(-97.8,39.3),Missouri:P(-92.4,37.55)};
const line=(pts)=>'M'+pts.map(([lo,la])=>P(lo,la).join(',')).join('L');
const seg=(a,b,n=20)=>Array.from({length:n+1},(_,i)=>[a[0]+(b[0]-a[0])*i/n,a[1]+(b[1]-a[1])*i/n]);
const lines=[
 [line(seg([-98.4,38.0],[-84.3,38.0],60)),'38°00′N',P(-98.35,38.0),'start',-5],
 [line(seg([-97.0,37.3],[-97.0,46.0],30)),'97°00′W',P(-97.0,45.75),'start',4],
 [line(seg([-93.8333,40.45],[-93.8333,43.6],20)),'93°50′W',P(-93.8333,40.45),'middle',13],
 [line(seg([-97.9,45.1667],[-91.0,45.1667],30)),'45°10′N',P(-91.0,45.1667),'start',4],
 [line(seg([-84.82,37.7],[-84.82,39.3],10)),'OH–IN line',P(-84.82,37.62),'middle',12]
];
const PL={'Decatur, IL':[39.84,-88.95],'Des Moines, IA':[41.59,-93.62],'Frankfort, IN':[40.28,-86.51],'Lincoln, NE':[40.81,-96.70],'Mexico, MO':[39.17,-91.88],'Quincy, IL':[39.94,-91.41],
'Dawson, MN':[44.93,-96.05],'Mason City, IA':[43.15,-93.20],'Omaha, NE':[41.26,-95.94],'Sergeant Bluff, IA':[42.40,-96.36],'Emmetsburg, IA':[43.11,-94.68],'Sheldon, IA':[43.18,-95.86],
'Mankato, MN':[44.16,-94.00],'Decatur, IN':[40.83,-84.94],'Logansport, IN':[40.75,-86.36],'Gibson City, IL':[40.46,-88.37],'Emporia, KS':[38.40,-96.18],'Ackley, IA':[42.55,-93.05],
'Buffalo, IA':[41.46,-90.72],'Cedar Rapids (E), IA':[41.98,-91.67],'Lafayette, IN':[40.42,-86.88],'Iowa Falls, IA':[42.52,-93.27],'Creve Coeur, IL':[40.65,-89.59],'Kansas City, MO':[39.10,-94.58],
'Camanche, IA':[41.79,-90.26],'Gilman, IL':[40.77,-87.99],'Brewster, MN':[43.70,-95.47],'Danville, IL':[40.12,-87.63],'Volga, SD':[44.32,-96.93],'Portage, IN':[41.58,-87.18]};
const plants=Object.fromEntries(Object.entries(PL).map(([k,[la,lo]])=>[k,P(lo,la)]));
const cities=[['Chicago',41.88,-87.63],['St. Louis',38.63,-90.2],['Minneapolis',44.98,-93.27]].map(([n,la,lo])=>[n,P(lo,la)]);
const CR=JSON.parse(fs.readFileSync(process.argv[3]||'/home/claude/vegoil-repo/dashboard/dlv_crush.json')).plants;
const crush=Object.fromEntries(CR.map(([f,loc,la,lo])=>[f+'|'+loc,P(lo,la)]));
const out={v:2,W,H,st,abbr:ABBR,lab,terr,tlab,lines,plants,cities,crush};
fs.writeFileSync(process.argv[2],JSON.stringify(out));
console.log('W',W,'H',H,'bytes',JSON.stringify(out).length,'states',st.length);
