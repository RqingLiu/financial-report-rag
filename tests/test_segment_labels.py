from finrag.ingestion.segments import extract_segment_labels

SOURCE = b"""
<html>
<ix:header><xbrli:context id="a">
  <xbrldi:explicitMember dimension="us-gaap:StatementBusinessSegmentsAxis">
    acme:AcmeCloudServicesSegmentMember
  </xbrldi:explicitMember>
</xbrli:context><xbrli:context id="b">
  <xbrldi:explicitMember dimension="us-gaap:StatementBusinessSegmentsAxis">
    acme:InternationalSegmentMember
  </xbrldi:explicitMember>
</xbrli:context><xbrli:context id="product">
  <xbrldi:explicitMember dimension="us-gaap:ProductOrServiceAxis">
    acme:WINMember
  </xbrldi:explicitMember>
</xbrli:context><xbrli:context id="hidden">
  <xbrldi:explicitMember dimension="us-gaap:StatementBusinessSegmentsAxis">
    acme:XYZMember
  </xbrldi:explicitMember>
</xbrli:context></ix:header>
<table>
<tr><td>ACS (2)</td><td><ix:nonFraction contextRef="a">26</ix:nonFraction></td></tr>
<tr><td>Profit</td><td><ix:nonFraction contextRef="a">4</ix:nonFraction></td></tr>
<tr><td>International</td><td><ix:nonFraction contextRef="b">10</ix:nonFraction></td></tr>
<tr><td>WIN</td><td><ix:nonFraction contextRef="product">4</ix:nonFraction></td></tr>
<tr style="display: none"><td>XYZ</td><td><ix:nonFraction contextRef="hidden">4</ix:nonFraction></td></tr>
</table></html>
"""


def test_only_distinct_corroborated_segment_labels():
    member = "acme:AcmeCloudServicesSegmentMember"
    assert extract_segment_labels(SOURCE, {"ticker": "ACME"}) == {
        "ACS": member,
        "Acme Cloud Services": member,
    }
    assert extract_segment_labels(b"<p>Legacy filing</p>", {"ticker": "ACME"}) == {}
