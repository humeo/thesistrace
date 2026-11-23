"""Certify retained tracking input coverage before upgrading D1 from 0011 to 0012."""

from thesistrace.data.cloud_publication import stage_forward_coverage
from thesistrace.migrations.cloud_settlement_0010 import certify_index, main


def certify(versions, store, read, put):
    return certify_index(
        versions, store, read, put, stage_forward_coverage, "forward_upgrade_0011"
    )


if __name__ == "__main__":
    main(certify, __doc__)
