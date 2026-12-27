"""Impact agent: read-only. Checks the ticket's claim against billing data and sizes it."""
from sqlalchemy import distinct, func, select

from ..billing_updates import facts_for
from ..catalog import _dup_rows, _misrated
from ..db import MediationJob, PbfMap, RatedCdr, SwitchFile, Tariff, session
from ..schemas import Impact, ImpactIn


def run(q: ImpactIn) -> Impact:
    e = {k: v[0] for k, v in q.entities.items()}
    with session() as s:
        if q.code == "PBF_MAP_NOT_FOUND" and "product_id" in e:
            pid = e["product_id"]
            mapped, known = s.get(PbfMap, pid), s.get(Tariff, pid)
            job = s.get(MediationJob, e["job_id"]) if "job_id" in e else None
            facts = [f"PBF map for {pid} {'exists' if mapped else 'is missing'}.",
                     f"Tariff for {pid} {'exists' if known else 'is missing'}."]
            if job:
                facts.append(f"Job {job.job_id} is {job.status} with {job.cdr_count:,} CDRs.")
            return Impact(corroborated=not mapped, facts=facts, cdrs=job.cdr_count if job else 0)

        if q.code == "METAFILE_NOT_RECEIVED" and {"node", "seq"} <= e.keys():
            f = s.get(SwitchFile, (e["node"], e["seq"]))
            if not f:
                return Impact(corroborated=False, facts=[f"No file {e['node']}/{e['seq']} in the landing area."])
            return Impact(corroborated=f.data_present and not f.meta_present, cdrs=f.cdr_count, facts=[
                f"Data file {f.node}/{f.seq} is {'present' if f.data_present else 'missing'}.",
                f"Metafile {f.node}/{f.seq} is {'present' if f.meta_present else 'missing'}.",
                f"{f.cdr_count:,} CDRs are {f.status}."])

        if q.code in ("DUPLICATE_CDR_SPIKE", "TARIFF_RATE_MISMATCH") and "batch_id" in e:
            b = e["batch_id"]
            total = s.scalar(select(func.count()).where(RatedCdr.batch_id == b, RatedCdr.status == "STAGED"))
            if not total:
                return Impact(corroborated=False, facts=[f"Batch {b} has no staged CDRs."])
            if q.code == "DUPLICATE_CDR_SPIKE":
                ids, what = [r.row_id for r in _dup_rows(s, b)], "duplicate CDRs"
            else:
                ids, what = [c.row_id for c, _ in _misrated(s, b)], "CDRs rated differently from the tariff"
            subs = s.scalar(select(func.count(distinct(RatedCdr.subscriber))).where(RatedCdr.row_id.in_(ids)))
            return Impact(corroborated=bool(ids), cdrs=len(ids), subscribers=subs, facts=[
                f"Batch {b} has {len(ids)} {what} out of {total:,} staged rows ({len(ids) / total:.1%}).",
                f"{subs} subscribers are affected."])
        checked = facts_for(s, q.code, e)
        if checked:
            ok, facts, accounts = checked
            return Impact(corroborated=ok, facts=facts, subscribers=accounts)
    return Impact(corroborated=None, facts=["The ticket names no object that can be checked in the billing database."])
