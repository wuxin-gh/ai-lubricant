a = """
"SoftExportLimitEnabled =
    IF (device twin:settings/v2/inverter/MeterCTConfigW.BIT04= 1
    Then True
    Else False

If SoftExportLimitEnabled
THEN device twin:settings/v2/inverter/SoftLimitPower
ELSE null"
"""

print(a.replace('\n', ''))
