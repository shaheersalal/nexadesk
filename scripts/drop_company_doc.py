"""
Remove one seed document from ONE company's knowledge base.

    python scripts/drop_company_doc.py <company_id> <filename>            # dry run
    python scripts/drop_company_doc.py <company_id> <filename> --apply

Deliberately not delete_doc_chunks(): a doc_id is uuid5(NAMESPACE, filename)
with no company in it, so deleting by doc_id strips that document from every
company that has it seeded. This collects points under a company_id filter and
deletes them by id, and prints how many chunks elsewhere share the doc_id so
the blast radius is visible before anything goes.

The filename is filtered in Python rather than in Qdrant because the collection
has no keyword index on `filename`; filtering on an unindexed payload key is a
400, not a slow query.

Written for one specific cleanup: about_the_service.md describes the receptionist
as a service "for real estate agencies", which is right for a tenant and wrong
on Shaheer's own line, where it leaked that framing into studio answers.
"""
import asyncio
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from scripts.seed_knowledge import load_env  # noqa: E402


async def _company_points(client, collection, company_id):
    """Every point belonging to a company, payload included."""
    from qdrant_client.models import Filter, FieldCondition, MatchValue

    found, offset = [], None
    flt = Filter(must=[FieldCondition(
        key="company_id", match=MatchValue(value=company_id))])
    while True:
        points, offset = await client.scroll(
            collection_name=collection, scroll_filter=flt,
            limit=256, offset=offset, with_payload=True,
        )
        found.extend(points)
        if offset is None:
            return found


async def _count_doc(client, collection, doc_id) -> int:
    from qdrant_client.models import Filter, FieldCondition, MatchValue

    result = await client.count(
        collection,
        count_filter=Filter(must=[FieldCondition(
            key="doc_id", match=MatchValue(value=doc_id))]),
        exact=True,
    )
    return result.count


async def main() -> int:
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    apply = "--apply" in sys.argv
    if len(args) < 2:
        print(__doc__)
        return 2
    company_id, filename = args[0], args[1]

    load_env()
    from app.config import get_settings
    from app.dependencies import get_qdrant

    settings = get_settings()
    client = await get_qdrant(settings)
    collection = settings.QDRANT_COLLECTION

    points = await _company_points(client, collection, company_id)
    doomed = [p for p in points if (p.payload or {}).get("filename") == filename]

    counts: dict[str, int] = {}
    for p in points:
        name = (p.payload or {}).get("filename", "(no filename)")
        counts[name] = counts.get(name, 0) + 1

    print(f"company: {company_id}")
    print(f"before: {len(points)} chunks")
    for name, count in sorted(counts.items()):
        print(f"   {name:34} {count}{'   <- removing' if name == filename else ''}")

    if not doomed:
        print(f"\n{filename} is not in this company's knowledge base. Nothing to do.")
        return 0

    doc_ids = {(p.payload or {}).get("doc_id") for p in doomed} - {None}
    shared = sum([await _count_doc(client, collection, d) for d in doc_ids]) if doc_ids else 0
    print(f"\n{len(doomed)} chunks would be deleted from this company.")
    print(f"the same doc_id(s) hold {shared} chunks in total, so "
          f"{shared - len(doomed)} belong to other companies and are untouched.")

    if not apply:
        print("\ndry run - nothing deleted. Re-run with --apply.")
        return 0

    await client.delete(collection_name=collection,
                        points_selector=[p.id for p in doomed])

    after = await _company_points(client, collection, company_id)
    left = [p for p in after if (p.payload or {}).get("filename") == filename]
    survivors = sum([await _count_doc(client, collection, d) for d in doc_ids]) if doc_ids else 0
    print(f"\nafter: {len(after)} chunks, {len(left)} of {filename} remaining")
    print(f"other companies' copies still present: {survivors}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
