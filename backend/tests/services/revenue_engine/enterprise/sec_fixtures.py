"""Recorded-shape SEC / IAPD payloads (trimmed from live responses, 2026-11-27)."""

from __future__ import annotations

import json
from typing import Any

FTS_FORM_D: dict[str, Any] = {
    "hits": {
        "total": {"value": 2},
        "hits": [
            {
                "_id": "0002022625-24-000001:primary_doc.xml",
                "_source": {
                    "ciks": ["0002022625"],
                    "display_names": ["Nuveen Churchill Private Credit Fund  (CIK 0002022625)"],
                    "file_date": "2024-08-05",
                    "form": "D",
                    "adsh": "0002022625-24-000001",
                    "biz_states": ["NY"],
                    "biz_locations": ["New York, NY"],
                },
            },
            {
                "_id": "0001936785-23-000001:primary_doc.xml",
                "_source": {
                    "ciks": ["0001936785", "0001936783"],
                    "display_names": [
                        "PineBridge Private Credit III, L.P.  (CIK 0001936785)",
                        "PineBridge Private Credit III Parallel RFF, L.P.  (CIK 0001936783)",
                    ],
                    "file_date": "2023-08-25",
                    "form": "D/A",
                    "adsh": "0001936785-23-000001",
                    "biz_states": ["CT"],
                },
            },
            {"_id": "broken", "_source": {"ciks": [], "display_names": []}},
        ],
    }
}

IAPD_FIRMS: dict[str, Any] = {
    "hits": {
        "total": 1,
        "hits": [
            {
                "_source": {
                    "firm_source_id": "334739",
                    "firm_ia_full_sec_number": "801-12345",
                    "firm_name": "DERBY LANE PARTNERS, LLC",
                    "firm_other_names": ["DERBY LANE PARTNERS"],
                    "firm_ia_scope": "ACTIVE",
                    "firm_ia_address_details": json.dumps(
                        {"officeAddress": {"city": "NEW YORK", "state": "NY"}}
                    ),
                    "firm_relying_advisors": [{"firmId": "1"}],
                }
            }
        ],
    }
}

FORM_D_XML = b"""<?xml version="1.0"?>
<edgarSubmission>
  <submissionType>D</submissionType>
  <primaryIssuer>
    <cik>0002022625</cik>
    <entityName>Nuveen Churchill Private Credit Fund</entityName>
    <issuerAddress><city>NEW YORK</city><stateOrCountry>NY</stateOrCountry></issuerAddress>
    <issuerPhoneNumber>(212) 478-9200</issuerPhoneNumber>
    <entityType>Business Trust</entityType>
    <yearOfInc><value>2024</value></yearOfInc>
  </primaryIssuer>
  <relatedPersonsList>
    <relatedPersonInfo>
      <relatedPersonName><firstName>Kenneth</firstName><lastName>Kencel</lastName></relatedPersonName>
      <relatedPersonRelationshipList>
        <relationship>Executive Officer</relationship><relationship>Director</relationship>
      </relatedPersonRelationshipList>
    </relatedPersonInfo>
  </relatedPersonsList>
  <offeringData>
    <industryGroup>
      <industryGroupType>Pooled Investment Fund</industryGroupType>
      <investmentFundInfo>
        <investmentFundType>Other Investment Fund</investmentFundType>
      </investmentFundInfo>
    </industryGroup>
    <typeOfFiling><dateOfFirstSale><value>2024-07-19</value></dateOfFirstSale></typeOfFiling>
    <offeringSalesAmounts>
      <totalOfferingAmount>Indefinite</totalOfferingAmount>
      <totalAmountSold>210000000</totalAmountSold>
    </offeringSalesAmounts>
    <investors><totalNumberAlreadyInvested>1</totalNumberAlreadyInvested></investors>
  </offeringData>
</edgarSubmission>
"""
