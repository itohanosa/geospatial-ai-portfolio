"""Optional live Earth Engine processing; no interactive OAuth or browser credentials."""
import json
from datetime import date
from io import BytesIO
import ee
import requests
from PIL import Image

BOUNDS = [-76.25,39.48,-76.05,39.69]


def analyze(credentials, project, pre, post, bounds, vv_threshold=-17, vv_drop=-3, vh_drop=-2):
    # Run only on explicit request. Date end is exclusive.
    ee.Initialize(ee.ServiceAccountCredentials(credentials['client_email'], key_data=json.dumps(credentials)), project=project)
    aoi = ee.Geometry.Rectangle(bounds, geodesic=False)
    def track(im):
        return im.set('track_key', ee.String(im.get('orbitProperties_pass')).cat('_').cat(ee.Number(im.get('relativeOrbitNumber_start')).format('%d')))
    s1 = (ee.ImageCollection('COPERNICUS/S1_GRD').filterBounds(aoi)
          .filter(ee.Filter.eq('instrumentMode','IW')).filter(ee.Filter.eq('resolution_meters',10))
          .filter(ee.Filter.listContains('transmitterReceiverPolarisation','VV'))
          .filter(ee.Filter.listContains('transmitterReceiverPolarisation','VH')).map(track))
    a,b=s1.filterDate(*pre),s1.filterDate(*post)
    ha,hb=[c.aggregate_histogram('track_key').getInfo() for c in (a,b)]
    shared=set(ha)&set(hb)
    if not shared: raise ValueError('No matched radar track. Try longer acquisition windows.')
    selected=sorted(shared,key=lambda k:(-min(ha[k],hb[k]),k))[0]
    a,b=[c.filter(ee.Filter.eq('track_key',selected)) for c in (a,b)]
    def mask(im):
        ang=im.select('angle')
        return im.select(['VV','VH']).updateMask(ang.gte(30).And(ang.lte(45)))
    r0,r1=[c.map(mask).median().clip(aoi) for c in (a,b)]
    delta=r1.subtract(r0).rename(['dVV','dVH'])
    sar=(r0.select('VV').gt(vv_threshold).And(r1.select('VV').lt(vv_threshold))
         .And(delta.select('dVV').lt(vv_drop)).And(delta.select('dVH').lt(vh_drop))).rename('candidate')
    def area(m):
        return float(ee.Image.pixelArea().rename('area').updateMask(m).reduceRegion(ee.Reducer.sum(),aoi,30,crs='EPSG:32618',maxPixels=10_000_000,tileScale=4).getInfo().get('area') or 0)/1e6
    def stats(m):
        valid=area(m.mask()); candidate=area(m.eq(1))
        return {'valid_area_km2':round(valid,3),'candidate_area_km2':round(candidate,3) if valid else None,'candidate_percentage':round(100*candidate/valid,2) if valid else None}
    def manifest(c):
        return c.aggregate_array('system:index').getInfo()
    def thumb(im,vis):
        url=im.clip(aoi).getThumbURL(dict(vis,region=aoi,dimensions=800,crs='EPSG:4326',format='png'))
        res=requests.get(url,timeout=90); res.raise_for_status()
        pic=Image.open(BytesIO(res.content)); pic.load(); buf=BytesIO(); pic.save(buf,format='PNG'); return buf.getvalue()
    images={
        'sentinel1_before':thumb(r0.select('VV'),{'min':-25,'max':0}),
        'sentinel1_after':thumb(r1.select('VV'),{'min':-25,'max':0}),
        'sentinel1_change':thumb(delta.select('dVV'),{'min':-8,'max':8,'palette':['blue','white','red']})}
    result={'study_area':'Upper Chesapeake Bay','pre_window':pre,'post_window':post,'bounds':bounds,'scale_m':30,'crs':'EPSG:32618','sar_thresholds_dB':{'post_VV':vv_threshold,'VV_drop':vv_drop,'VH_drop':vh_drop},'sar_manifest':{'track':selected,'pre':manifest(a),'post':manifest(b)},'sentinel_1':stats(sar),'sentinel_2':None,'sensor_agreement':None,'limitations':'Exploratory water-change candidates, differing sensor dates; not validated flood extent or damage.'}
    s2=ee.ImageCollection('COPERNICUS/S2_SR_HARMONIZED').filterBounds(aoi)
    c,d=s2.filterDate(*pre),s2.filterDate(*post)
    result['optical_manifest']={'pre':manifest(c),'post':manifest(d)}
    if result['optical_manifest']['pre'] and result['optical_manifest']['post']:
        def optical(im):
            scl=im.select('SCL'); valid=scl.eq(4).Or(scl.eq(5)).Or(scl.eq(6))
            x=im.select(['B2','B3','B4','B11']).multiply(.0001).updateMask(valid)
            g,w=x.select('B3'),x.select('B11'); den=g.add(w)
            return x.addBands(g.subtract(w).divide(den).updateMask(den.abs().gt(1e-6)).rename('MNDWI'))
        o0,o1=[col.map(optical).median().clip(aoi) for col in (c,d)]
        opt=o0.select('MNDWI').lt(0).And(o1.select('MNDWI').gt(0)).rename('candidate')
        agreement=sar.And(opt).rename('agreement')
        result['sentinel_2']=stats(opt); result['sensor_agreement']=stats(agreement)
        rgb={'bands':['B4','B3','B2'],'min':0,'max':.3}
        images.update(sentinel2_before=thumb(o0,rgb),sentinel2_after=thumb(o1,rgb),multisensor_change=thumb(agreement,{'min':0,'max':1,'palette':['263238','00e676']}))
    return result,images
