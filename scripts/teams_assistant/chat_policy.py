"""Known Graph chat kinds share one owner-controlled reply policy."""

def chat_policy(kind):
    if kind == 'oneOnOne':
        return {'setting':'direct_messages','requires_mention':False}
    if kind in ('group','meeting'):
        return {'setting':'group_mentions','requires_mention':True}
    return None
