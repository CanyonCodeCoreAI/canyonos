# SPDX-FileCopyrightText: 2026 Canyon Code, Inc.
# SPDX-License-Identifier: AGPL-3.0-only

# Three RAG answers to judge, written for this workflow: a question, the five
# chunks a retriever returned (not all of them useful), the answer a RAG system
# gave, and a reference answer. A request names one by its index, or brings its
# own (see workflow.py).

SAMPLES = [
    {
        "question": "How does a TCP connection get established?",
        "chunks": [
            "TCP opens a connection with a three-way handshake. The client sends a "
            "segment with the SYN flag set and an initial sequence number. The server "
            "replies with a segment that has both SYN and ACK set, acknowledging the "
            "client's sequence number and giving its own.",
            "The client completes the handshake by sending an ACK that acknowledges the "
            "server's sequence number. After this third segment both sides consider the "
            "connection established and may send data in either direction.",
            "UDP is a connectionless protocol. It sends datagrams without a handshake, "
            "without acknowledgements and without retransmission, which makes it a "
            "common choice for DNS lookups, voice calls and games.",
            "Sequence numbers let TCP put segments back in order and detect loss. Each "
            "side picks its initial sequence number at random, which makes it harder "
            "for an off-path attacker to inject segments into the connection.",
            "A TCP connection is closed with a separate exchange: each side sends a FIN "
            "and the other acknowledges it, so closing normally takes four segments "
            "and each direction is shut down independently.",
        ],
        "answer": "A TCP connection is set up with a three-way handshake. The client "
        "sends a SYN segment carrying its initial sequence number. The server answers "
        "with a SYN-ACK that acknowledges it and carries the server's own sequence "
        "number. The client then sends an ACK, and from that point both sides can send "
        "data. The initial sequence numbers are chosen at random. The handshake also "
        "negotiates the encryption keys for the connection.",
        "reference": "TCP establishes a connection with a three-way handshake. The "
        "client sends a SYN with an initial sequence number. The server responds with "
        "a SYN-ACK that acknowledges it and includes its own sequence number. The "
        "client finishes with an ACK, after which data can flow both ways.",
    },
    {
        "question": "What happens during the light-dependent reactions of photosynthesis?",
        "chunks": [
            "The light-dependent reactions take place in the thylakoid membranes of the "
            "chloroplast. Chlorophyll in photosystem II absorbs light, and the energy "
            "is used to split water into oxygen, protons and electrons.",
            "The electrons pass along an electron transport chain from photosystem II "
            "to photosystem I. As they move, protons are pumped into the thylakoid "
            "space, building a gradient that ATP synthase uses to make ATP.",
            "At photosystem I the electrons are energised by light again and are used "
            "to reduce NADP+ to NADPH. ATP and NADPH then carry energy and reducing "
            "power to the reactions that build sugars.",
            "The Calvin cycle runs in the stroma and does not need light directly. It "
            "fixes carbon dioxide with the enzyme RuBisCO and uses ATP and NADPH to "
            "produce three-carbon sugars.",
            "Plant cell walls are made mostly of cellulose, a polymer of glucose. "
            "Cellulose fibres give the wall its strength and are the most abundant "
            "organic polymer on Earth.",
        ],
        "answer": "In the light-dependent reactions, chlorophyll in photosystem II "
        "absorbs light and water is split, releasing oxygen. The freed electrons move "
        "through an electron transport chain to photosystem I, and the proton gradient "
        "this builds drives ATP synthase to make ATP. At photosystem I light energises "
        "the electrons again and they reduce NADP+ to NADPH. These reactions happen in "
        "the thylakoid membranes.",
        "reference": "The light-dependent reactions occur in the thylakoid membranes. "
        "Light absorbed by photosystem II drives the splitting of water, which "
        "releases oxygen. Electrons flow through a transport chain to photosystem I, "
        "creating a proton gradient that powers ATP synthesis. Photosystem I then "
        "uses light to reduce NADP+ to NADPH.",
    },
    {
        "question": "Why does the Moon show phases?",
        "chunks": [
            "The Moon does not make its own light. It shines by reflecting sunlight, "
            "and at any moment the half of the Moon facing the Sun is lit while the "
            "other half is dark.",
            "As the Moon orbits the Earth, about once every 29.5 days from one new "
            "moon to the next, we see its lit half from a changing angle. That "
            "changing view is what produces the phases.",
            "At new moon the Moon lies between the Earth and the Sun, so its lit side "
            "faces away from us. At full moon the Earth is between the two, and we see "
            "the whole lit side.",
            "A lunar eclipse happens when the Moon passes through the Earth's shadow. "
            "It can only occur at full moon, and not at every full moon, because the "
            "Moon's orbit is tilted by about five degrees.",
            "Tides are caused mainly by the Moon's gravity, which pulls the oceans "
            "into two bulges. Most coasts see two high tides and two low tides in "
            "a little over a day.",
        ],
        "answer": "The Moon shows phases because we see different amounts of its "
        "sunlit half as it orbits the Earth. The Moon only reflects sunlight, and one "
        "half of it is always lit. Over about 29.5 days our viewing angle changes, "
        "from new moon, when the lit side faces away from us, to full moon, when we "
        "see all of it. The phases are caused by the Earth's shadow falling on the "
        "Moon.",
        "reference": "The Moon shines by reflected sunlight, and half of it is always "
        "lit. As it orbits the Earth over about 29.5 days, we see that lit half from "
        "a changing angle, which gives the phases. At new moon the lit side faces "
        "away from the Earth, and at full moon we see all of it.",
    },
]
