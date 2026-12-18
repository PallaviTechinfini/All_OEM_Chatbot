from algolia import algolia_index

NO_COPY = ('NOT product_type:"Part with Model" AND NOT product_type:"Part with Model NLA" '
           'AND NOT tags:"Part-with-model"')

r = algolia_index.search("341241", {"filters": NO_COPY, "distinct": False, "hitsPerPage": 20})
print(r["nbHits"])
for h in r["hits"]:
    print(h["objectID"], h["vendor"], h["product_type"], h["sku"], h.get("barcode"))

# barcode theory check
for oid in ("45406112415921", "45681357029553"):
    print(oid, algolia_index.get_object(oid).get("barcode"))