SELECT
  tBT.*
FROM
  `tabBank Transaction` AS tBT
WHERE
  -- Still unassigned, regardless of whether the IBAN already has a Bank
  -- Account: another party may share the IBAN and still need one
  IFNULL(tBT.party, '') = ''

  AND tBT.docstatus != 2
  AND tBT.bank_party_iban IS NOT NULL
  GROUP BY
  -- One row per distinct sender on an IBAN, not per IBAN: several parties
  -- can share an IBAN, each still needing their own row to act on
  tBT.bank_party_iban, tBT.bank_party_name
