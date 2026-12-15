"""suggest a column's sensitivity from its name AND its table.

Plain words: the same column name means different things in different tables -- an `address` in a table of people
is a home address, in a table of organizations a business contact; a `code` beside a patient reference is a
clinical code. The old suggestion looked at the column name alone. This one first decides what kind of table it is
(people, a directory of professionals, organizations, clinical events about a patient, or none of these) from the
table's own column names, then classifies each column, and says why.

Deterministic: names only (no values, no model), the same answer every run. A suggestion, never a decision -- a
person reviews it (round 1), and a stored or reviewed classification is never replaced (semantic.save_semantic_columns).
"""
import re
from typing import Dict, Iterable, List, Optional

# ----------------------------------------------------------------------------------------------- word lists
# Compared with the column name lower-cased and stripped of separators ("first_name" -> "firstname").
_BARE_NAME_PARTS = {"first", "middle", "last", "maiden", "given", "family", "surname", "forename", "prefix",
                    "suffix", "nickname", "maidenname", "firstname", "lastname", "middlename", "givenname",
                    "familyname", "fullname", "personname"}
_STRONG_NAME_PARTS = {"maiden", "surname", "forename", "maidenname", "fullname", "personname"}
_NAME_FORMS = re.compile(r"^(first|last|full|middle|given|family|maiden)name$")     # the forms that are ALWAYS a person
_BIRTH = {"birthdate", "dateofbirth", "dob", "birthday"}
_GENDER = {"gender", "sex"}
_NATIONAL_ID = re.compile(r"socialsecurity|passport|nationalid|driverslicen[sc]e|driverlicen[sc]e|taxpayerid")
_SSN = re.compile(r"(^|[^a-z])ssn([^a-z0-9]|$)")          # a word of its own: not "class_name" squeezed together
_DRIVERS_BARE = {"drivers", "driver", "driverslicence", "driverslicense"}
_SPECIAL_ANYWHERE = re.compile(r"ethnicity|ethnicorigin|religion|sexualorientation|politicalaffiliation|tradeunion")
_SPECIAL_IN_PEOPLE = {"race", "religion", "ethnic"}
_DEATH = {"deathdate", "dateofdeath", "deathday", "dod"}
_PERSONAL_ATTRS = {"marital", "maritalstatus", "birthplace", "placeofbirth", "nationality", "citizenship",
                   "language", "occupation"}
_LOCATION = re.compile(r"^(address\d*|addressline\d*|street\w*|city|town|county|countycode|fips|zip|zipcode|postal|"
                       r"postalcode|postcode|lat|latitude|lon|lng|long|longitude|geo\w*|coordinates?)$")
_PERSONAL_MONEY = re.compile(r"income|networth|creditscore|expense|spending|coverage")   # pay: the name rules below
_PROFESSIONAL = {"npi", "speciality", "specialty", "licensenumber", "licencenumber", "registrationnumber",
                 "practitionerid", "profession"}
_ORG_MARKERS = {"revenue", "npi", "ownership", "industry", "utilization", "website", "taxid", "vatnumber",
                "employees", "employeecount"}
_ORG_TABLES = re.compile(r"organi[sz]ation|compan|vendor|supplier|payer|insurer|store|branch|office|facilit|"
                         r"hospital|clinic|bank|partner|manufacturer|carrier|agency|institution")
_PEOPLE_TABLES = re.compile(r"customer|client|member|person|people|contact|employee|patient|student|guest|"
                            r"subscriber|user|resident|citizen|applicant|candidate|passenger|tenant_?person")
_MEMBER_NUMBER = {"memberid", "membernumber", "subscriberid", "subscribernumber", "policynumber", "beneficiaryid"}
_DEVICE_SERIAL = {"udi", "serialnumber", "deviceserial"}
_CLINICAL_TABLES = re.compile(r"condition|diagnos|medication|prescription|procedure|allerg|immuni[sz]|observation|"
                              r"careplan|encounter|vital|labresult|symptom|treatment|imaging|device|suppl")
_CLINICAL_VALUES = {"value", "result", "notes", "note", "finding", "outcome"}
_CLINICAL_SUFFIX = re.compile(r"(code|description|desc|reaction|severity|bodysite|modality)\d*$")
_NOT_CLINICAL = re.compile(r"(system|id|ref|uid|key)\d*$")
_LEGACY_WHY = {"Financial": "a person's money (bank, card or pay)", "Health": "a health term",
               "Credential": "a secret or credential", "Employee": "an employee's evaluation",
               "Commercial": "commercial terms"}
DEFAULT_CLASS = {"PII": "Confidential", "Financial": "Restricted", "Health": "Restricted", "Credential": "Restricted",
                 "Employee": "Confidential", "Commercial": "Confidential"}
_PII_LABEL_BY_REASON = (("name", "Name"), ("national identifier", "National ID"), ("birth", "Date of Birth"),
                        ("e-mail", "Email"), ("phone", "Phone"), ("address", "Address"), ("location", "Address"),
                        ("special category", "Special category"), ("member number", "Member ID"),
                        ("device", "Device ID"), ("death", "Date of Death"))


def _norm(name: str) -> str:
    return re.sub(r"[^a-z0-9]", "", (name or "").lower())


def table_kind(table_name: Optional[str], column_names: Iterable[str]) -> Dict[str, bool]:
    """What kind of table this is, judged from its own column names (and its name for organizations / clinical)."""
    cols = {_norm(c) for c in column_names}
    raw = [(c or "").lower() for c in column_names]
    tname = _norm(table_name or "")
    # a strong name part is a person on its own ("lastname", "maiden"); a weak one ("first", "last") only beside
    # another sign of a person -- a ledger's "first" / "last" dates are not names
    strong = {c for c in cols if _NAME_FORMS.match(c) or c in _STRONG_NAME_PARTS}
    weak = {c for c in cols if c in _BARE_NAME_PARTS} - strong
    cues = sum([bool(strong or weak), bool(cols & _BIRTH), bool(cols & _GENDER),
                any(_NATIONAL_ID.search(c) for c in cols) or any(_SSN.search(c) for c in raw)])
    people = (len(strong) >= 2 or (bool(strong) and bool(weak)) or cues >= 2
              or ("name" in cols and bool(cols & (_GENDER | _BIRTH))))
    patient_ref = any("patient" in c for c in raw)
    professional = people and bool(cols & _PROFESSIONAL) and not (cols & _BIRTH) \
        and not any(_NATIONAL_ID.search(c) or _SSN.search(c) for c in cols)
    organization = (not people and "name" in cols
                    and (bool(_ORG_TABLES.search(tname)) or bool(cols & _ORG_MARKERS)))
    clinical = patient_ref and not people and (
        bool(_CLINICAL_TABLES.search(tname)) or any(_CLINICAL_SUFFIX.search(c) and not _NOT_CLINICAL.search(c)
                                                     for c in cols))
    return {"people": people, "professional": professional, "organization": organization,
            "clinical": clinical, "patient_ref": patient_ref}


def _r(category: Optional[str], reason: str, cls: Optional[str] = None) -> Dict[str, Optional[str]]:
    return {"category": category, "classification": cls or DEFAULT_CLASS.get(category, "Internal"), "reason": reason}


def classify(column_name: str, kind: Dict[str, bool]) -> Dict[str, Optional[str]]:
    """{category, classification, reason, pii_label} for one column in a table of `kind` (see table_kind)."""
    out = _classify(column_name, kind)
    out["pii_label"] = out.pop("label", None)
    if out["category"] == "PII" and not out["pii_label"]:
        out["pii_label"] = next((lbl for word, lbl in _PII_LABEL_BY_REASON if word in out["reason"]), "Personal")
    return out


def _classify(column_name: str, kind: Dict[str, bool]) -> Dict[str, Optional[str]]:
    c = _norm(column_name)
    low = (column_name or "").lower()
    people, clinical = kind.get("people"), kind.get("clinical")

    # 1. anywhere: national identifiers and special categories (Restricted)
    if _NATIONAL_ID.search(c) or _SSN.search(low) or (people and c in _DRIVERS_BARE):
        return _r("PII", "a national identifier (social security, passport, driver's licence)", "Restricted")
    if _SPECIAL_ANYWHERE.search(c) or (people and c in _SPECIAL_IN_PEOPLE):
        return _r("PII", "a special category of personal data (racial or ethnic origin, religion and the like)",
                  "Restricted")
    if c in _DEATH:
        return _r("PII", "a person's date of death")

    # 2. a table of people
    if people:
        if c in _BARE_NAME_PARTS or _NAME_FORMS.match(c) or c == "name":
            return _r("PII", "part of a person's name, in a table of people")
        if c in _BIRTH:
            return _r("PII", "a date of birth, in a table of people")
        if c in _GENDER or c in _PERSONAL_ATTRS:
            return _r("PII", "a personal attribute, in a table of people")
        if _LOCATION.match(c) or "address" in c or "phone" in c or "email" in c:
            if kind.get("professional"):
                return _r(None, "a practice address or contact, in a directory of professionals (business contact)")
            return _r("PII", "a home address or location, in a table of people")
        if _PERSONAL_MONEY.search(c) and not c.endswith("id"):
            return _r("Financial", "a person's own income or spending, in a table of people")

    # 2b.: a bare `name` in a table named for people or customers is a person's name
    if kind.get("people_table") and c in ("name", "fullname") and not kind.get("organization"):
        return _r("PII", "a name, in a table of customers or people")

    # 3. an organizations table: contacts are business contacts
    if kind.get("organization") and (_LOCATION.match(c) or "address" in c or "phone" in c or "email" in c
                                     or c in {"fax", "website"}):
        return _r(None, "a business contact, in a table of organizations")

    # 4. beside a patient reference: member numbers, device serials, clinical facts
    if kind.get("patient_ref") and c in _MEMBER_NUMBER:
        return _r("PII", "an insurance member number, beside a patient")
    if clinical:
        if c in _DEVICE_SERIAL:
            return _r("PII", "a device serial number, in a patient's clinical record")
        if not _NOT_CLINICAL.search(c) and (_CLINICAL_SUFFIX.search(c) or c in _CLINICAL_VALUES):
            return _r("Health", "a clinical code, description or result, in a patient's clinical record")

    # 5. the name alone (the rules that held before); a pointer or identifier is never the data it points to
    if _NOT_CLINICAL.search(c) and re.search(r"diagnos|medical|treatment|allerg|prescription", low):
        return _r(None, "a reference to a record, not the data itself")
    import semantic        # the name rules that held before -- ONE list, kept in semantic.py (lazy: no cycle)
    for pattern, category in semantic._SENSITIVITY_CATEGORY_PATTERNS:
        if re.search(pattern, low):
            if category == "PII":
                label = semantic.detect_pii_category(column_name) or "Personal"
                out = _r("PII", f"personal data by its name ({label.lower()})")
                out["label"] = label
                return out
            return _r(category, _LEGACY_WHY[category] + " (by its name)")
    return _r(None, "no sign of personal, health, financial or secret data in its name or its table")


def _unprefixed(column_name: str, table_name: Optional[str]) -> str:
    """"n_name" in nation is "name" -- a first word abbreviating the column's OWN table
    is dropped before classifying (TPC-H and older enterprise naming); the same rule as value matching."""
    import value_links
    words = value_links._tokens(column_name)
    if len(words) >= 2 and value_links._abbreviates(words[0], table_name or ""):
        return "_".join(words[1:])
    return column_name


def classify_table(table_name: Optional[str], column_names: List[str]) -> Dict[str, Dict[str, Optional[str]]]:
    plain = {c: _unprefixed(c, table_name) for c in column_names}
    kind = table_kind(table_name, list(plain.values()))
    kind["people_table"] = bool(_PEOPLE_TABLES.search(_norm(table_name or "")))
    return {c: classify(plain[c], kind) for c in column_names}
