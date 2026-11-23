"""Certify retained universe memberships before upgrading D1 from 0010 to 0011."""

from thesistrace.data.cloud_publication import stage_membership_coverage
from thesistrace.migrations.cloud_settlement_0010 import certify_index, main


def certify(versions, store, read, put):
    return certify_index(
        versions, store, read, put, stage_membership_coverage, "membership_upgrade_0010"
    )


if __name__ == "__main__":
    main(certify, __doc__)
