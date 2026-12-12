"""Trusted work identities, derived only from authenticated Graph membership."""
import re
import uuid


_DOMAIN = re.compile(r'[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+\Z')


class MembershipPolicy:
    def __init__(self,config):
        self.home=str(uuid.UUID(config['tenant_id']))
        rules=config.get('trusted_work_tenants',[])
        if not isinstance(rules,list) or len(rules)>16:
            raise ValueError('Trusted work tenants must be a bounded explicit list')
        self.trusted={}
        for rule in rules:
            if not isinstance(rule,dict) or set(rule)!={'tenant_id','email_domains'}:
                raise ValueError('Invalid trusted work tenant rule')
            if not isinstance(rule['tenant_id'],str):
                raise ValueError('Trusted work tenant identifiers must be UUID strings')
            tenant=str(uuid.UUID(rule['tenant_id']))
            domains=rule['email_domains']
            if tenant==self.home or tenant in self.trusted:
                raise ValueError('Trusted work tenants must be unique external tenants')
            if not isinstance(domains,list) or not 1<=len(domains)<=16:
                raise ValueError('Each trusted work tenant requires exact email domains')
            clean=set()
            for domain in domains:
                if not isinstance(domain,str) or len(domain)>253 or not _DOMAIN.fullmatch(domain.lower()):
                    raise ValueError('Trusted work email domains must be exact DNS names')
                clean.add(domain.lower())
            self.trusted[tenant]=clean

    def allows(self,member):
        return self.refusal(member) is None

    def refusal(self,member):
        """None when the member is a trusted work identity, else the fixed check that failed (never a value)."""
        if not isinstance(member,dict):return 'member_malformed'
        user=member.get('userId')
        roles=member.get('roles',[])
        if not isinstance(user,str) or not user.strip() or not isinstance(roles,list) or any(not isinstance(r,str) for r in roles):
            return 'member_malformed'
        if any(r.lower()=='guest' for r in roles):return 'member_guest'
        try:
            tenant=str(uuid.UUID(member.get('tenantId','')))
        except (ValueError,TypeError,AttributeError):
            return 'member_malformed'
        if tenant==self.home:return None
        if tenant not in self.trusted:return 'member_tenant'
        email=member.get('email')
        if not isinstance(email,str) or len(email)>320 or any(c.isspace() or ord(c)<32 for c in email):
            return 'member_email'
        local,separator,domain=email.rpartition('@')
        return None if separator and local and '@' not in local and domain.lower() in self.trusted[tenant] else 'member_email'


class TrustedMembers(frozenset):
    """Trusted member ids of one chat read; when empty, `refusal` names the fixed check that emptied it."""
    REFUSALS=('member_malformed','member_guest','member_tenant','member_email','self_missing')

    def __new__(cls,ids=(),refusal=None):
        value=super().__new__(cls,ids)
        value.refusal=refusal if refusal in cls.REFUSALS else None
        return value
