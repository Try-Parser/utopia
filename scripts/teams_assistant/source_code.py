"""Mask complete credential-bearing code statements before strict source guards.

This is a read-only projection, never execution or a configuration exemption.
Unparseable/ambiguous source is retained for the common fail-closed guard.
"""
import ast
import re

from .privacy import contains_sensitive_configuration


_MARKER='# [Work source statement withheld]'
_CODE_SUFFIXES={'.py','.pyi','.java','.js','.jsx','.ts','.tsx','.mjs','.cjs'}


def _credential_name(value):
    compact=re.sub(r'[^a-z0-9]','',value.lower())
    return bool(re.search(r'(?:password|passwd|pwd|apikey|clientsecret|accesstoken|refreshtoken|authtoken|privatekey|secret|token)$',compact))


def _credential_target(target):
    if isinstance(target,ast.Name):return _credential_name(target.id)
    if isinstance(target,ast.Attribute):return _credential_name(target.attr)
    if isinstance(target,ast.Subscript):
        return isinstance(target.slice,ast.Constant) and isinstance(target.slice.value,str) and _credential_name(target.slice.value)
    if isinstance(target,(ast.Tuple,ast.List)):return any(_credential_target(item) for item in target.elts)
    return False


def _python_ranges(text):
    try:tree=ast.parse(text)
    except (SyntaxError,ValueError,RecursionError):return []
    parents={child:parent for parent in ast.walk(tree) for child in ast.iter_child_nodes(parent)}
    ranges=[]
    for node in ast.walk(tree):
        sensitive=False
        if isinstance(node,ast.Assign):sensitive=any(_credential_target(target) for target in node.targets)
        elif isinstance(node,(ast.AnnAssign,ast.AugAssign,ast.NamedExpr)):sensitive=_credential_target(node.target)
        elif isinstance(node,ast.arg):sensitive=_credential_name(node.arg)
        elif isinstance(node,ast.keyword):sensitive=node.arg is not None and _credential_name(node.arg)
        elif isinstance(node,ast.Dict):
            sensitive=any(isinstance(key,ast.Constant) and isinstance(key.value,str) and _credential_name(key.value) for key in node.keys)
        elif isinstance(node,ast.Constant) and isinstance(node.value,str):
            sensitive=contains_sensitive_configuration(node.value)
        if not sensitive:continue
        statement=node
        while not isinstance(statement,ast.stmt) and statement in parents:statement=parents[statement]
        if isinstance(statement,ast.stmt) and getattr(statement,'end_lineno',None):
            ranges.append((statement.lineno,statement.end_lineno))
    return ranges


def _complete_statement(line):
    """Only bounded single-line Java/JS statements with closed lexical delimiters."""
    if not line.rstrip().endswith(';'):return False
    stack=[];quote=None;escaped=False
    for index,char in enumerate(line):
        if quote:
            if escaped:escaped=False
            elif char=='\\':escaped=True
            elif char==quote:quote=None
            continue
        if char in ('"',"'",'`'):quote=char
        elif line[index:index+2] in ('//','/*'):return False
        elif char in '([{':stack.append(char)
        elif char in ')]}':
            if not stack or stack.pop()!={')':'(',']':'[','}':'{'}[char]:return False
    return not quote and not stack


def _unambiguous_code_lines(lines):
    """Track comments; a multiline string makes line-only masking ambiguous."""
    eligible=set();block=False
    for number,line in enumerate(lines,1):
        if not block:eligible.add(number)
        quote=None;escaped=False;index=0
        while index<len(line):
            char=line[index];pair=line[index:index+2]
            if block:
                if pair=='*/':block=False;index+=2;continue
            elif quote:
                if escaped:escaped=False
                elif char=='\\':escaped=True
                elif char==quote:quote=None
            elif pair=='//':break
            elif pair=='/*':block=True;index+=2;continue
            elif char in ('"',"'",'`'):quote=char
            index+=1
        if quote:return None
    return None if block else eligible


def sanitize_work_code(text,suffix):
    """Return the same number of original lines, masking whole safe code ranges."""
    if not isinstance(text,str) or suffix not in _CODE_SUFFIXES or len(text)>131072:return text
    lines=text.splitlines(keepends=True)
    if suffix in ('.py','.pyi'):
        ranges=_python_ranges(text)
    else:
        ranges=[]
        eligible=_unambiguous_code_lines(lines)
        if eligible is None:return text
        for number,line in enumerate(lines,1):
            targets=re.findall(r'[A-Za-z_$][A-Za-z0-9_.$\[\]\x27"]*\s*(?::|=(?!=))',line)
            if number in eligible and any(_credential_name(target) for target in targets) and _complete_statement(line):
                ranges.append((number,number))
    marker=_MARKER if suffix in ('.py','.pyi') else '// [Work source statement withheld]'
    for start,end in ranges:
        for index in range(start-1,min(end,len(lines))):
            original=lines[index]
            newline='\r\n' if original.endswith('\r\n') else ('\n' if original.endswith('\n') else '')
            indent=re.match(r'[ \t]*',original)[0]
            lines[index]=indent+marker+newline
    return ''.join(lines)
