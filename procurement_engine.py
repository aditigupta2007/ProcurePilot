"""ProcurePilot electrical bid leveling, v1.
Input: raw PDF-reader JSON and Gemini structured JSON for each document.
Output: JSON; no network calls. Unsupported formats/ambiguous matches require review.
Run: python procurement_engine.py
"""
import json
import re
import unicodedata
from pathlib import Path
from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
from evidence_validator import validate_document

ROOT = Path(__file__).resolve().parent
def norm(s):
    return ' '.join(unicodedata.normalize('NFKC', str(s or '')).casefold().split())
def dec(s):
    try:
        v = Decimal(str(s).replace(',', '').replace('%','').strip())
        return v if v.is_finite() and v >= 0 else None
    except (InvalidOperation, ValueError):
        return None
def money(x):
    return float(x.quantize(Decimal('.01'), rounding=ROUND_HALF_UP)) if x is not None else None
def field(fields, *names):
    hits = [f for f in fields if norm(f['field_name']) in {norm(n) for n in names}]
    return hits[0] if len(hits)==1 else {}
def val(f):
    return f.get('value')
def source(raw, page, row, text):
    return {'document': raw['document'], 'page':page, 'row':row, 'source_text':text}
def pages(raw, phrase):
    return [source(raw,p['page_number'],None,line.strip()) for p in raw['pages']
            for line in p.get('text','').splitlines() if phrase in norm(line)]
def raw_rows(raw, is_boq):
    """Read actual table columns, not AI row labels. Unsupported layouts abstain."""
    result=[]
    for p in raw['pages']:
        for table in p.get('tables', []):
            if not table: continue
            h=[norm(s) for s in table[0]]
            def col(*names):
                return next((i for i,s in enumerate(h) if s in names),None)
            ref=col('id','ref','item','item no','item reference')
            desc=col('material','description / offered specification','description','item description')
            quantity=col('qty','quantity')
            unit=col('unit','uom')
            spec=col('mandatory specification','specification')
            amount=col('amount inr','amount','extended line amount','line amount')
            rate=col('net inr','net unit rate','unit rate','list inr','list price')
            discount=col('disc','discount')
            if None in (ref,desc,quantity,unit) or (is_boq and spec is None): continue
            for r in table[1:]:
                def get(i): return r[i] if i is not None and i<len(r) else None
                if not get(ref) or not get(desc): continue
                result.append({'ref':str(get(ref)), 'description':str(get(desc)),
                    'spec':str(get(spec) or ''), 'unit':get(unit),'qty':dec(get(quantity)),
                    'amount':dec(get(amount)), 'rate':dec(get(rate)), 'discount':dec(get(discount)),
                    'discount_required':discount is not None,
                    'source':source(raw,p['page_number'],str(get(ref)),' | '.join(str(v or '') for v in r))})
    return result

def canonical_qty(q,u):
    if q is None: return None,None
    s=norm(u)
    if s in ('m','metre','meter','metres','meters'): return q,'m'
    if s in ('each','ea','nos','no','pcs','pc','piece','pieces','unit'): return q,'each'
    match=re.fullmatch(r'(?:coil|roll|drum)s?\s*\(\s*(\d+(?:\.\d+)?)\s*m\s*\)',s)
    if match: return q*Decimal(match[1]),'m'
    if s in ('km','kilometre','kilometer'): return q*1000,'m'
    return None,None

def identity(s):
    # Compare the material name, not the supplier's own numbering.
    s=norm(s.split(';')[0]).replace('mm²','sq mm').replace('mm2','sq mm')
    s=re.sub(r'(?<=\d)\s*(?=[a-z])',' ',s)
    return re.sub(r'\s+',' ',s).strip()

def tokens(s):
    return re.findall(r'[a-z0-9]+(?:[.-][a-z0-9]+)*',norm(s))
def phrase_present(s,phrase):
    a=tokens(s); b=tokens(phrase)
    return bool(b) and any(a[i:i+len(b)]==b for i in range(len(a)-len(b)+1))
def technical(b,q):
    # Explicit minimums are numeric; all other clauses require literal equivalent tokens.
    # No claim of compliance from unrelated numbers or from an AI paraphrase.
    offered=q['description']+' '+q['spec']
    results=[]
    for clause in [c.strip() for c in b['spec'].split(',') if c.strip()]:
        m=re.fullmatch(r'min(?:imum)?\s+(\d+(?:\.\d+)?)\s*([a-z]+)(?:\s+(.*))?',norm(clause))
        status='review'; actual=None
        if m:
            required=Decimal(m[1]); unit=m[2]; suffix=m[3] or ''
            pattern=r'(?<![\w.])(\d+(?:\.\d+)?)\s*'+re.escape(unit)+r'(?!\w)'
            if suffix: pattern+=r'\s+'+re.escape(suffix)+r'\b'
            nums=re.findall(pattern,norm(offered))
            if len(nums)==1 and not re.search(r'\b(?:no|not|without|except|alternative|or)\b',norm(offered)):
                actual=nums[0]+' '+unit+((' '+suffix) if suffix else '')
                status='meets' if Decimal(nums[0])>=required else 'deviates'
        elif phrase_present(offered,clause) and not re.search(r'\b(?:no|not|without|except|alternative|or)\b',norm(offered)):
            status='meets'; actual=clause
        elif norm(clause)=='frls-h' and phrase_present(offered,'FR only'):
            status='deviates'; actual='FR only'
        results.append({'requirement':clause,'offered':actual,'status':status,
                        'sources':[b['source'],q['source']]})
    return results

def verified_field(doc, report, group, *names):
    fs=doc[group]; f=field(fs,*names)
    if not f: return {},False
    i=next(i for i,x in enumerate(fs) if x is f)
    path=f'procurement_data.{group}[{i}]'
    ok=any(x['path']==path and x['status']=='literal_value_found' for x in report['fact_checks'])
    return f, ok
def cost(raw, data, report, rows, currency):
    out={'currency':currency,'materials_subtotal':None,'quoted_payable':None,'landed_cost':None,
         'packing':None,'freight':None,'unloading':None,'tax':None,'sources':[],'issues':[]}
    issues=out['issues']
    def get(*names):
        f,ok=verified_field(data,report,'price_summary',*names)
        if f: out['sources']+=f.get('evidence',[])
        return f,ok
    if not rows or any(r['amount'] is None for r in rows):
        issues.append('Missing line amount or unsupported pricing table')
        return out
    subtotal=sum(r['amount'] for r in rows)
    out['materials_subtotal']=money(subtotal)
    out['sources'] += [r['source'] for r in rows]
    for r in rows:
        if r['qty'] is None or r['rate'] is None or (r['discount_required'] and r['discount'] is None):
            issues.append('Cannot verify price arithmetic for row '+r['ref']); continue
        if r['discount'] is not None and r['discount']>100:
            issues.append('Invalid discount for row '+r['ref']); continue
        calc=r['qty']*r['rate']*(1-(r['discount'] or Decimal(0))/100)
        if abs(calc-r['amount'])>Decimal('.01'):
            issues.append('Line amount mismatch for row '+r['ref'])
    f,ok=get('material subtotal','goods subtotal')
    if not ok or dec(val(f)) is None or abs(dec(val(f))-subtotal)>Decimal('.01'):
        issues.append('Material subtotal cannot be reconciled')
    for key,names in [('packing',('packing charges',)),('freight',('freight charges',)),('unloading',('loading and unloading charges','unloading charges'))]:
        f,ok=get(*names)
        value=dec(val(f)) if ok else None
        if ok and norm(val(f))=='included': value=Decimal(0)
        # Explicit inclusion in the delivery terms is sufficient for incremental unloading cost only.
        if key=='unloading' and not f:
            ev=pages(raw,'ground unloading included')
            if ev: value=Decimal(0); out['sources']+=ev
        out[key]=money(value)
        if value is None: issues.append(key.capitalize()+' cost unknown')
    f,ok=get('gst rate','tax rate'); tax_rate=dec(val(f)) if ok else None
    f,ok=get('gst amount','tax amount'); tax=dec(val(f)) if ok else None
    out['tax']=money(tax)
    f,ok=get('grand total','quoted payable amount','total payable')
    quoted=dec(val(f)) if ok else None
    out['quoted_payable']=money(quoted)
    if tax_rate is None or tax is None or quoted is None:
        issues.append('Tax or quoted payable not verified')
    if all(out[k] is not None for k in ('packing','freight','unloading')) and tax_rate is not None and tax is not None and quoted is not None:
        pre_tax=subtotal+sum(Decimal(str(out[k])) for k in ('packing','freight','unloading'))
        expected_tax=(pre_tax*tax_rate/100).quantize(Decimal('.01'),rounding=ROUND_HALF_UP)
        if abs(tax-expected_tax)>Decimal('.01') or abs(quoted-pre_tax-tax)>Decimal('.01'):
            issues.append('Tax or gross total does not reconcile')
        if not issues: out['landed_cost']=money(pre_tax+tax)
    return out

def commercial(raw, data, report, boq):
    # Expose every requirement and offer with citations; automatic judgment only for explicit, supported rules.
    aliases={
        'quotation validity':('quotation validity','quotations validity'),
        'price variation conditions':('price variation conditions',),
        'payment terms':('payment terms',),
        'delivery location':('delivery location',),
        'unloading responsibility':('unloading responsibility','delivery location'),
        'stock availability':('stock availability',),
        'transit insurance':('transit insurance',),
        'replacement policy':('replacement policy','warranty replacement','warranty'),
        'return policy':('return policy','restocking charges'),
        'floor shifting responsibility':('floor shifting responsibility',)}
    results=[]
    for req in boq['commercial_terms']:
        k=norm(req['field_name']); f,ok=verified_field(data,report,'commercial_terms',*aliases.get(k,(k,)))
        if k=='unloading responsibility':
            separate,separate_ok=verified_field(data,report,'commercial_terms','unloading responsibility')
            f,ok=(separate,separate_ok) if separate else verified_field(data,report,'commercial_terms','delivery location')
        a=norm(val(req)); b=norm(val(f)); status='review'
        evid=req.get('evidence',[])+f.get('evidence',[])
        if not f:
            status='not_applicable' if k=='floor shifting responsibility' and a=='not required' else 'not_stated'
            if k=='unloading responsibility':
                ev=pages(raw,'ground unloading included')
                if ev: status='meets'; evid+=ev
        elif ok:
            if a==b: status='meets'
            elif k=='quotation validity':
                x=re.search(r'at least\s*(\d+)\s*days',a); y=re.fullmatch(r'(\d+) days',b)
                if x and y: status='meets' if int(y[1])>=int(x[1]) else 'deviates'
            elif k=='price variation conditions' and a=='fixed price on po':
                if b=='fixed on po': status='meets'
                elif 'revision' in b: status='deviates'
            elif k=='payment terms' and b=='100% advance': status='deviates'
            elif k=='delivery location' and a=='site delivery':
                if b.startswith('site'): status='meets'
                elif 'warehouse' in b: status='deviates'
            elif k=='unloading responsibility':
                ev=pages(raw,'ground unloading included')
                if ev: status='meets'; evid+=ev
                elif 'buyer unloading' in b: status='deviates'
            elif k=='transit insurance' and a=='supplier transit insurance':
                if 'supplier insured' in b: status='meets'
                elif 'buyer risk' in b: status='deviates'
            elif k=='replacement policy' and b=='factory service': status='deviates'
            elif k=='return policy':
                x=re.search(r'at most\s*(\d+(?:\.\d+)?)%',a); y=re.search(r'(\d+(?:\.\d+)?)% restocking on sealed returns',b)
                if x and y: status='meets' if Decimal(y[1])<=Decimal(x[1]) else 'deviates'
                elif b=='full refund on sealed returns': status='meets'
                elif b=='no returns': status='deviates'
            elif k=='stock availability':
                x=re.search(r'stock within (\d+) working days, non-stock within (\d+) days',a)
                y=re.fullmatch(r'(\d+) working days(?: / (\d+) days)?',b)
                non,non_ok=verified_field(data,report,'commercial_terms','non-stock lead time','delivery schedule')
                n=re.search(r'(\d+) days',norm(val(non)))
                if x and y and (y[2] or (n and non_ok)):
                    status='meets' if int(y[1])<=int(x[1]) and int(y[2] or n[1])<=int(x[2]) else 'deviates'
                    evid+=non.get('evidence',[])
        results.append({'term':req['field_name'],'required':val(req),'offered':val(f),'status':status,'sources':evid})
    return results

def cable_quantity_tolerance(raw, is_boq):
    """Read an explicit, symmetric tolerance from source text, not AI labels.

    Unsupported, contradictory or qualified statements remain for manual review.
    Only a recognized label at the start of a line is automatically parsed.
    """
    label = re.compile(r"^(cable|quantity) tolerances?\b")
    pattern = re.compile(
        r"^(cable|quantity) tolerances?\s*:?\s*"
        r"(?:max(?:imum)?\.?\s*:?\s*)?"
        r"(?:\+\s*/\s*-|±)\s*(\d+(?:\.\d+)?)\s*%"
        + (r"(?:;\s*actual delivered quantity must meet boq)?" if is_boq else "")
        + r"\s*\.?$"
    )
    sources, parsed = [], set()
    invalid = False
    for page in raw.get('pages', []):
        for line in page.get('text', '').splitlines():
            normalized = norm(line)
            if not label.match(normalized):
                continue
            sources.append(source(raw, page['page_number'], None, line.strip()))
            match = pattern.fullmatch(normalized)
            if not match:
                invalid = True
                continue
            value = Decimal(match[2])
            if not (0 <= value <= 100):
                invalid = True
                continue
            parsed.add((match[1], value))
    if invalid or len(parsed) != 1:
        return None, sources
    return next(iter(parsed)), sources


def analyze(boq_raw, boq_structured, quotations):
    """quotations: list of (raw_json, structured_json) pairs. Returns JSON-safe dict."""
    boq=boq_structured['procurement_data']; br=validate_document(boq_raw,boq_structured)
    required=raw_rows(boq_raw,True); warnings=[]
    if not required: raise ValueError('No supported BOQ material table found; manual review required.')
    if len({r['ref'] for r in required})!=len(required): raise ValueError('Duplicate BOQ references')
    if {r['ref'] for r in required}!={str(m['item_reference']) for m in boq['materials']}:
        warnings.append('BOQ table and extracted item references differ')
    project=val(field(boq['document_details'],'project name'))
    required_tol, required_tol_sources=cable_quantity_tolerance(boq_raw, True)
    ai_required_tol=field(boq['procurement_requirements'],'quantity tolerances','quantity tolerance','cable tolerance','cable quantity tolerance')
    suppliers=[]; material=[]; tech=[]; terms=[]
    for raw, structured in quotations:
        data=structured['procurement_data']; report=validate_document(raw,structured)
        name=val(field(data['document_details'],'supplier name')) or raw['document']
        currency_field,currency_ok=verified_field(data,report,'document_details','currency')
        currency=val(currency_field) if currency_ok else None
        sid=raw['document']; rows=raw_rows(raw,False); matched=set(); blocked=[]; row_results=[]
        if not rows: blocked.append('No supported quote material table found')
        if len({r['ref'] for r in rows})!=len(rows): blocked.append('Duplicate quote references')
        if not report['citation_checks_passed'] or not br['citation_checks_passed']: blocked.append('Source verification incomplete')
        if {r['ref'] for r in rows}!={str(m['item_reference']) for m in data['materials']}: blocked.append('Quote table and extracted item references differ')
        for b in required:
            hits=[(i,r) for i,r in enumerate(rows) if identity(r['description'])==identity(b['description'])]
            base={'supplier_id':sid,'supplier':name,'boq_reference':b['ref'],'material':b['description'],'required_quantity':float(b['qty']) if b['qty'] is not None else None,'required_unit':b['unit'],'sources':[b['source']]}
            if len(hits)!=1 or hits[0][0] in matched:
                status='missing_or_unmatched' if not hits else 'ambiguous'
                base.update(status=status,offered_quantity=None,offered_unit=None,line_amount=None,leveled_amount=None,
                            sources=[b['source']]+[r['source'] for r in rows])
                blocked.append(f'{b["ref"]}: {status}')
            else:
                i,q=hits[0]; matched.add(i)
                bq,bu=canonical_qty(b['qty'],b['unit']); qq,qu=canonical_qty(q['qty'],q['unit'])
                status='review' if bq is None or qq is None or bu!=qu else ('shortfall' if qq<bq else ('excess' if qq>bq else 'meets'))
                normalized_rate=q['amount']/qq if qq and q['amount'] is not None and bu==qu else None
                # Leveled prices are indicative only when more/less than required was quoted.
                leveled=normalized_rate*bq if normalized_rate is not None and bq is not None else None
                base.update(status=status,quote_reference=q['ref'],offered_quantity=float(q['qty']) if q['qty'] is not None else None,
                            offered_unit=q['unit'],normalized_required_quantity=float(bq) if bq is not None else None,
                            normalized_offered_quantity=float(qq) if qq is not None else None,normalized_unit=bu,
                            line_amount=money(q['amount']),normalized_unit_rate=float(normalized_rate) if normalized_rate is not None else None,
                            leveled_amount=money(leveled),sources=[b['source'],q['source']])
                if status!='meets': blocked.append(f'{b["ref"]}: quantity {status}')
                checks=technical(b,q)
                if not checks: blocked.append(f'{b["ref"]}: no recognized requirement')
                for c in checks:
                    tech.append({'supplier_id':sid,'boq_reference':b['ref'],**c})
                    if c['status']!='meets': blocked.append(f'{b["ref"]}: {c["requirement"]} {c["status"]}')
            material.append(base); row_results.append(base)
        if len(matched)!=len(rows): blocked.append('Unmatched extra quote rows')
        pricing=cost(raw,data,report,rows,currency)
        if not currency or norm(currency)!='inr': blocked.append('Currency not supported for same-currency INR ranking')
        if pricing['landed_cost'] is None: blocked.append('Landed cost incomplete or unreconciled')
        comparisons=commercial(raw,data,report,boq)
        terms.extend({'supplier_id':sid,**c} for c in comparisons)
        # Mandatory evidence: report declarations, never claim authentic certificates.
        declarations=[{'field':f['field_name'],'value':val(f),'sources':f.get('evidence',[])} for f in data['procurement_requirements']]
        evidence_refs=[]; evidence_findings=[]
        requirements=[
            ('conformity',('conformity declaration','conformity certificate')),
            ('dealership',('dealership reference','dealership certificate')),
            ('batch purity',('batch test','batch purity certificate')),
            ('manufacturing',('manufacture','manufacturing date'))]
        for keyword, needles in requirements:
            reqs=[f for f in boq['procurement_requirements'] if keyword in norm(f['field_name']) or keyword in norm(val(f))]
            if not reqs: continue
            found=[e for needle in needles for e in pages(raw,needle)
                   if not re.search(r'\b(?:no|not supplied|missing|unavailable)\b',norm(e['source_text']))]
            evidence_refs+=found
            evidence_findings.append({'requirement':keyword,'status':'reference_found_verify_document' if found else 'missing_or_unverified',
                'sources': [e for f in reqs for e in f.get('evidence',[])]+found})
            if not found: blocked.append('Mandatory '+keyword+' evidence missing or unverified')
        # Prefer explicit source text over potentially omitted/mislabeled AI fields.
        offered_tol, offered_tol_sources=cable_quantity_tolerance(raw, False)
        if required_tol_sources or ai_required_tol:
            state='review'
            if required_tol is not None and offered_tol is not None and required_tol[0]==offered_tol[0]:
                state='meets' if offered_tol[1]<=required_tol[1] else 'deviates'
            terms.append({'supplier_id':sid,'term':'Quantity tolerance',
                          'required':('max +/-'+str(required_tol[1])+'%') if required_tol is not None else val(ai_required_tol),
                          'offered':('+/-'+str(offered_tol[1])+'%') if offered_tol is not None else None,
                          'status':state,
                          'sources':(required_tol_sources or ai_required_tol.get('evidence',[]))+offered_tol_sources})
            if state!='meets': blocked.append('Quantity tolerance '+state)
        coverage=round(sum(r['status']=='meets' for r in row_results)/len(required),4)
        citation_coverage=round(sum(e['status'] in ('page_match','row_match') for e in report['evidence_checks'])/max(1,report['total_evidence']),4)
        confidence=min(coverage,citation_coverage,0.8)
        if blocked: confidence=0.0
        supplier={'supplier_id':sid,'name':name,'pricing':pricing,'scope_matches':sum(r['status']=='meets' for r in row_results),
                  'required_items':len(required),'blocking_issues':blocked,'mandatory_evidence':declarations,
                  'evidence_schedule_sources':evidence_refs,'evidence_findings':evidence_findings,
                  'eligibility':'blocked' if blocked else 'conditional_review',
                  'human_review_required':True,'confidence_score':confidence,
                  'confidence_basis':'Screening score: minimum of exact-quantity scope coverage and verified citation coverage, capped at 0.8 pending independent evidence review, zero if blocked. Not calibrated probability or certificate approval.'}
        suppliers.append(supplier)
    candidates=sorted([s for s in suppliers if not s['blocking_issues'] and not warnings],key=lambda s:s['pricing']['landed_cost'])
    best=candidates[0] if candidates else None
    recommendation={'status':'conditional_shortlist' if best else 'no_recommendation',
        'recommended_supplier':best['name'] if best else None,'supplier_id':best['supplier_id'] if best else None,
        'ranked_supplier_ids':[s['supplier_id'] for s in candidates],
        'reason':'Lowest reconciled landed cost among scope-matched, stated-spec-matched offers; verify mandatory certificates and commercial terms before award.' if best else 'No offer passed scope, stated-spec and known-cost screening.',
        'savings_vs_next_candidate':money(Decimal(str(candidates[1]['pricing']['landed_cost']))-Decimal(str(best['pricing']['landed_cost']))) if len(candidates)>1 else None,
        'human_review_required':True,'confidence_score':best['confidence_score'] if best else 0.0,
        'sources':([e for s in candidates for e in s['pricing']['sources']+s['evidence_schedule_sources']]+[e for t in terms if t['term']=='Quantity tolerance' and t['supplier_id'] in {s['supplier_id'] for s in candidates} for e in t['sources']]) if best else []}
    return {'status':'completed','project_name':project,'suppliers':suppliers,'material_comparison':material,
            'technical_comparison':tech,'commercial_comparison':terms,'recommendation':recommendation,
            'warnings':warnings+['Mandatory evidence and certificate authenticity require human verification. No unconditional award.',
            'Unsupported descriptions, units, layouts or specification expressions are not guessed.'],
            'processing_metadata':{'engine_version':'1.1','model':'none (deterministic Python; uses upstream AI extraction)','additional_api_cost':0}}

def main():
    def read(p): return json.loads(p.read_text(encoding='utf-8'))
    pairs=[]
    for f in sorted((ROOT/'structured_outputs').glob('*_structured.json')):
        structured=read(f); raw=read(ROOT/'outputs'/(f.stem.removesuffix('_structured')+'.json'))
        pairs.append((raw,structured))
    boqs=[p for p in pairs if norm(p[1]['procurement_data']['document_type'])=='boq']
    quotes=[p for p in pairs if p not in boqs]
    if len(boqs)!=1 or not quotes: raise ValueError('Need exactly one BOQ and at least one quotation')
    result=analyze(*boqs[0],quotes)
    folder=ROOT/'comparison_outputs'; folder.mkdir(exist_ok=True)
    dest=folder/'analysis.json'; dest.write_text(json.dumps(result,ensure_ascii=False,indent=2),encoding='utf-8')
    for s in result['suppliers']:
        print(s['name'],'| landed cost:',s['pricing']['landed_cost'],'|',s['eligibility'])
        for issue in s['blocking_issues']: print(' -',issue)
    print('Recommendation:',result['recommendation']['recommended_supplier'])
    print('Human review required. Saved:',dest)
if __name__=='__main__':
    main()
