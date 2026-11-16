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
        if not isinstance(member,dict):return False
        user=member.get('userId')
        roles=member.get('roles',[])
        if (not isinstance(user,str) or not user.strip() or not isinstance(roles,list)
                or any(not isinstance(r,str) or r.lower()=='guest' for r in roles)):
            return False
        try:
            tenant=str(uuid.UUID(member.get('tenantId','')))
        except (ValueError,TypeError,AttributeError):
            return False
        if tenant==self.home:return True
        if tenant not in self.trusted:return False
        email=member.get('email')
        if not isinstance(email,str) or len(email)>320 or any(c.isspace() or ord(c)<32 for c in email):
            return False
        local,separator,domain=email.rpartition('@')
        return bool(separator and local and '@' not in local and domain.lower() in self.trusted[tenant])
