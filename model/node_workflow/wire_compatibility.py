"""Read-only compatibility index for one wire gesture, never used to commit."""
from collections import defaultdict

from .editing import connection_candidate
from .loops import BEGIN, END, paired_blocks
from .typing import concrete_types


class WireCompatibility:
    def __init__(self, graph, registry, anchor, replacing=()):
        self.graph, self.registry, self.anchor, self.replacing = graph, registry, anchor, replacing
        self.ports = {}
        self.links = defaultdict(list)
        groups, nodes = {}, {}
        for node in graph['nodes']:
            node_id = node['id']
            nodes[node_id] = node
            definition = registry.definitions.get(node['kind'])
            if definition is None:
                continue
            for is_output, ports in ((False, definition.input_ports(node['params'])),
                                     (True, definition.output_ports(node['params']))):
                for port in ports:
                    key = (node_id, is_output, port.key)
                    self.ports[key] = port
                    if port.type_group:
                        group = (node_id, port.type_group)
                        first = groups.setdefault(group, key)
                        if first != key:
                            self._link(first, key)

        fixed_target = ((anchor[0], anchor[2]) if not anchor[1]
                        and anchor in self.ports and not self.ports[anchor].multiple else None)
        edges = [edge for edge in graph['connections']
                 if edge not in replacing and (edge[2], edge[3]) != fixed_target]
        incoming, directions = defaultdict(list), defaultdict(list)
        for source, output, target, input_ in edges:
            a, b = (source, True, output), (target, False, input_)
            incoming[b].append(a)
            if a in self.ports and b in self.ports:
                self._link(a, b, b)
            first, second = (target, source) if anchor[1] else (source, target)
            directions[first].append(second)
        self.incoming = incoming
        self.cyclic = set()
        pending = [anchor[0]]
        while pending:
            value = pending.pop()
            if value not in self.cyclic:
                self.cyclic.add(value)
                pending.extend(directions.get(value, ()))

        # Only edits into End.block or a transparent link feeding it can
        # change which implicit feedback type edges exist.
        self.block_inputs = set()
        if any(node['kind'] == BEGIN and node['params'].get('feedback') == 'yes' for node in nodes.values()):
            pending = [(key, False, 'block') for key, node in nodes.items() if node['kind'] == END]
            while pending:
                key = pending.pop()
                if key not in self.block_inputs:
                    self.block_inputs.add(key)
                    pending.extend((a[0], False, 'value') for a in incoming.get(key, ())
                                   if a[2] == 'value' and a[0] in nodes
                                   and nodes[a[0]]['kind'] in {'core.preview', 'core.reroute'})
            pairs, _, _ = paired_blocks({**graph, 'connections': edges})
            for end, begin in pairs.items():
                a, b = (begin, True, 'value'), (end, False, 'result')
                if nodes[begin]['params'].get('feedback', 'no') == 'yes' and a in self.ports and b in self.ports:
                    self._link(a, b)

        self.components = {}
        seen = set()
        for key in self.ports:
            if key not in seen:
                keys, choices = self._walk((key,))
                seen.update(keys)
                # Share one compact type set between all ports in a component.
                types = frozenset(choices)
                self.components.update(dict.fromkeys(keys, types))

    def _link(self, a, b, input_key=None):
        self.links[a].append((b, input_key))
        self.links[b].append((a, input_key))

    def _walk(self, roots, detach=None):
        seen, choices = set(), set()
        pending = list(roots)
        while pending:
            key = pending.pop()
            if key in seen:
                continue
            seen.add(key)
            kind = self.ports[key].data_type
            if kind != 'any':
                choices.add(kind)
                if detach is not None and len(concrete_types(choices)) > 1:
                    return seen, choices  # Unambiguously incompatible.
            for other, input_key in self.links.get(key, ()):
                if detach is None or input_key != detach:
                    pending.append(other)
        return seen, choices

    def accepts(self, other):
        anchor = self.anchor
        if (other[1] == anchor[1] or other[0] in self.cyclic or
                anchor not in self.ports or other not in self.ports):
            return False
        a, b = (anchor, other) if anchor[1] else (other, anchor)
        declared = {self.ports[key].data_type for key in (a, b)} - {'any'}
        if len(concrete_types(declared)) > 1:
            return False
        if b in self.block_inputs:
            try:
                connection_candidate(self.graph, self.registry, (a[0], a[2]), (b[0], b[2]),
                                     replacing=self.replacing)
            except ValueError:
                return False
            return True
        choices = self.components[a] | self.components[b]
        if len(concrete_types(choices)) <= 1:
            return True
        if self.ports[b].multiple or not self.incoming.get(b):
            return False
        # Replacing an occupied single input can release inferred types.
        # Only walk those two components, skipping the removed incoming edges.
        return len(concrete_types(self._walk((a, b), detach=b)[1])) <= 1
