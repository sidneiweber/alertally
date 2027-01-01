"""Filters of the active alert list, kept in the address."""
from utils.enrichment import enrich_alerts

SEVERITIES = ('Critical', 'Error', 'Warning', 'Info', 'Debug', 'Unknown', 'No severity')
ACK = ('none', 'mine')


def read_filters(args):
    """Only the filters in use. Unknown values of fixed lists are ignored."""
    filters = {
        'severity': args.get('severity') if args.get('severity') in SEVERITIES else None,
        'ack': args.get('ack') if args.get('ack') in ACK else None,
        'service': args.get('service', '').strip()[:24],
        'owner': args.get('owner', '').strip()[:120],
    }
    return {key: value for key, value in filters.items() if value}


def apply_filters(rows, filters, services, email):
    if 'service' in filters or 'owner' in filters:
        enrich_alerts(rows, services)

    def matches(alert):
        ack = alert.get('ack_by')
        return (filters.get('severity') in (None, alert.get('severity'))
                and ('ack' not in filters or (not ack if filters['ack'] == 'none' else ack == email))
                and ('service' not in filters
                     or any(str(service['_id']) == filters['service'] for service in alert['services']))
                and filters.get('owner') in (None, alert.get('owner')))
    return [alert for alert in rows if matches(alert)]
